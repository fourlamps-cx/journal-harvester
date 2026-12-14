# -*- coding: utf-8 -*-
r"""CDP 批量下载器（人工验证接力版）。

与 legacy/browser_cdp_download.py 的区别（这是为 Elsevier/Cloudflare 场景重写的）：
  1. attach 到 start_cdp_browser.py 起的**持久**浏览器（profile 保留机构登录 + 过验证 cookie）。
  2. Elsevier（10.1016/）专走「文章页 → 解析带 md5 token 的 pdfft 直链 → goto 导航」：
     下载事件落在新标签页/内联渲染都接得住（上下文级监听 + 网络栈响应捕获兜底）；
     ctx.request.get 会 403（2026-11-19 实测），不用。
  3. 验证页自动轮询等待：你在浏览器窗口手动过一次验证 → 检测到下载事件后自动继续下一批，
     不需要人回来敲回车。同一个 profile 过一次后，后续同域下载通常不再拦。
  4. 文件名按「年_一作_题名」规范，落盘前校验 %PDF- magic；输出夹紧在 out-dir 内。
  5. manifest 幂等断点续跑：status=ok 的跳过；写回保留原有全部列（oa_url/topic 等）。

用法：
  # 1) 起持久浏览器（只需一次；别关那个浏览器窗口）
  harvest browser                      # 或双击仓库根目录的 启动CDP浏览器.bat

  # 临时几篇（不用领刊）：
  harvest cdp --dois 10.1016/j.jgg.2026.04.014

  # 名下刊批量（manifest 至少含 doi 列；pii 留空自动从 Crossref 补）：
  harvest cdp [--journal JDS]
"""
import argparse
import csv
import ipaddress
import json
import os
import pathlib
import re
import shutil
import socket
import sys
import time
import urllib.parse
import urllib.request

try:
    sys.stdout.reconfigure(errors="replace")
except Exception:
    pass

FIELDS = ["source", "doi", "pii", "title", "year", "month", "first_author",
          "journal", "volume", "issue", "pages", "type", "url",
          "oa_channel", "status", "file", "note"]

VERIFY_URL_PARTS = ("cfts/init", "turnstile", "security verification",
                    "request verification", "captcha", "challenge",
                    "请稍候", "just a moment", "__cf_chl")

CHALLENGE_TEXT = ("are you a robot", "captcha challenge", "verify you are human",
                  "请稍候", "just a moment", "security verification",
                  "checking your browser", "确认您是真人")

# DOI 只放行 10.x/xxx 形态 + 限定字符集：杜绝把任意输入拼进 Crossref/doi.org URL
_DOI_RE = re.compile(r"^10\.\d{4,9}/[A-Za-z0-9._;()/:#%+-]+$")

# cdp_fetch 的所有直接 HTTP 请求只打这些公开 API host（浏览器导航不走这里）
_ALLOWED_HOSTS = ("api.crossref.org", "api.openalex.org", "doi.org")
_UA = "journal-harvester/1.1 (CDP fetch; +https://github.com/fourlamps-cx/journal-harvester)"


def check_doi(doi):
    if not _DOI_RE.fullmatch(doi or "") or ".." in doi:
        raise ValueError(f"非法 DOI: {(doi or '')[:80]!r}")
    return doi


def is_pdf(b):
    return b[:5] == b"%PDF-" or (len(b) > 20000 and b"%PDF-" in b[:2048])


def safe_name(year, fam, title):
    s = f"{year or 'NA'}_{fam or 'NA'}_{(title or '').strip()[:60]}".strip()
    return re.sub(r'[\\/:*?"<>|\r\n\t]', "", s).rstrip(". ")


def _assert_safe_url(url):
    """SSRF 防护：https-only + host 白名单 + 解析 IP 阻断私网/环回/链路本地/保留段。
    cdp_fetch 只直接请求固定的公开 API host；PDF/文章页全走真浏览器导航，不经这里。"""
    sp = urllib.parse.urlsplit(url)
    host = (sp.hostname or "").lower()
    if sp.scheme != "https" or host not in _ALLOWED_HOSTS:
        raise ValueError(f"URL 不在 https 白名单内: {url[:80]!r}")
    infos = socket.getaddrinfo(host, sp.port or 443, type=socket.SOCK_STREAM)
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            raise ValueError(f"host 解析到受限 IP（SSRF 防护拦截）: {host} -> {ip}")


def crossref_meta(doi):
    """取 PII / 题名 / 年份 / 一作（用于补 manifest + 命名）。失败返回 {}。"""
    try:
        check_doi(doi)
        url = f"https://api.crossref.org/works/{check_doi(doi)}"
        _assert_safe_url(url)
        # requests 比 urllib 更稳（Crossref 会按 UA 限流）；失败再退回 urllib
        try:
            import requests
            r = requests.get(url, headers={"User-Agent": _UA,
                                           "Accept": "application/json"}, timeout=30)
            if r.status_code != 200:
                return {}
            m = r.json()["message"]
        except Exception:
            req = urllib.request.Request(url, headers={"User-Agent": _UA})
            with urllib.request.urlopen(req, timeout=20) as r:
                if r.status != 200:
                    return {}
                m = json.load(r)["message"]
        alt = m.get("alternative-id") or []
        pii = next((x for x in alt if re.fullmatch(r"S\d{16}", str(x))), "")
        authors = m.get("author") or []
        fam = ""
        if authors:
            fam = str(authors[0].get("family") or "")
        yr = ""
        dp = (m.get("published") or m.get("issued") or {}).get("date-parts") or [[]]
        if dp and dp[0]:
            yr = str(dp[0][0])
        title = (m.get("title") or [""])[0]
        # Crossref 有时带 HTML 实体标签
        title = re.sub(r"<[^>]+>", "", title)
        return {"pii": pii, "title": title, "year": yr, "first_author": fam,
                "journal": (m.get("container-title") or [""])[0]}
    except Exception as e:
        print(f"  [meta] crossref 失败 {doi}: {type(e).__name__}", flush=True)
        return {}


def article_url(doi, pii):
    if pii:
        return f"https://www.sciencedirect.com/science/article/pii/{pii}"
    return "https://doi.org/" + doi


def find_pdfft(page, pii):
    """在文章页找带 md5 token 的主文 PDF 直链（Elsevier 必需；裸 URL 会被 403）。
    优先 md5= 直链（最稳），其次 crasolve 链接；PII 匹配的优先。"""
    best, best_score = None, -1
    for i in range(page.locator("a[href]").count()):
        h = page.locator("a[href]").nth(i).get_attribute("href") or ""
        if "/pdfft?" not in h or "main.pdf" not in h:
            continue
        score = 0
        if "md5=" in h:
            score += 2
        if pii and pii in h:
            score += 1
        if score > best_score:
            best, best_score = h, score
    if not best:
        return None
    return best if best.startswith("http") else "https://www.sciencedirect.com" + best


def _looks_like_challenge(page):
    """识别 Cloudflare / ScienceDirect 的真人验证页（标题或正文）。"""
    try:
        u = (page.url or "").lower()
        t = (page.title() or "").lower()
    except Exception:
        return False
    if any(k in u or k in t for k in VERIFY_URL_PARTS):
        return True
    try:
        body = page.locator("body").inner_text(timeout=2500).lower()
    except Exception:
        return False
    return any(k in body for k in CHALLENGE_TEXT)


def is_verify_page(page):
    return _looks_like_challenge(page)


def _article_ready(page, pii):
    """文章页真正可读：URL 对得上、不是 challenge、正文有内容。"""
    try:
        u = page.url or ""
        if pii and f"/science/article/pii/{pii}" not in u:
            return False
        if _looks_like_challenge(page):
            return False
        txt = page.locator("body").inner_text(timeout=3000)
        return len(txt.strip()) > 400
    except Exception:
        return False


def _wait_for_article(ctx, page, pii, verify_wait, verbose=True):
    """文章页被 Cloudflare 拦时，聚焦验证标签页并等待人工完成；完成后返回文章页。"""
    waited = 0
    prompted = False
    while waited < verify_wait:
        candidates = []
        for p in list(ctx.pages):
            try:
                u = p.url or ""
            except Exception:
                continue
            if (not pii) or (f"/science/article/pii/{pii}" in u):
                candidates.append(p)
        for p in candidates:
            if _article_ready(p, pii):
                return p
        if not prompted:
            for p in list(ctx.pages):
                try:
                    if _looks_like_challenge(p):
                        p.bring_to_front()
                        break
                except Exception:
                    pass
            print("\n  >>> 需要人工验证：浏览器里出现 Cloudflare CAPTCHA"
                  "（标题「请稍候…」/「Are you a robot?」）。")
            print(f"  >>> 请在浏览器窗口完成验证，脚本会自动等待并继续（上限 {verify_wait}s）。\n",
                  flush=True)
            prompted = True
        page.wait_for_timeout(2000)
        waited += 2
        if verbose and waited % 10 == 0:
            print(f"  [wait-verify] {waited}s", flush=True)
    return None


def has_institution(page):
    try:
        txt = page.locator("body").inner_text(timeout=8000)
        expected = os.environ.get("EXPECTED_INSTITUTION", "").strip()
        markers = ["Brought to you by"]
        if expected:
            markers.append(expected)
        low = txt.lower()
        return any(m.lower() in low for m in markers)
    except Exception:
        return False


def _safe_path(base_dir, *parts):
    """拼接并夹紧：显式拒绝 .. 段、abspath 归一化、最终路径必须落在 base_dir 内。
    所有落盘路径（PDF/坏页改名/manifest 写回）都经这里，杜绝数据侧内容带出路径段。"""
    for seg in parts:
        if ".." in str(seg):
            raise ValueError(f"路径含 .. : {str(seg)[:60]!r}")
    base_abs = os.path.abspath(base_dir)
    p = os.path.abspath(os.path.join(base_abs, *parts))
    if os.path.commonpath([base_abs, p]) != base_abs:
        raise ValueError("路径越界")
    return p


def _save_pdf_bytes(root, relname, body, tag, row, verbose=True):
    """把浏览器栈里抓到的 PDF 字节落盘（体量/魔数校验 + 路径夹紧）。返回 (ok, note)。"""
    if len(body) < 15000:
        note = f"pdf-too-small ({len(body)}B)"
        if verbose:
            print(f"  [FAIL] {note}", flush=True)
        return False, note
    rel_clean = os.path.basename(str(relname))   # 只留文件名，杜绝任何目录段
    p = _safe_path(root, rel_clean)
    if os.path.dirname(p) != os.path.abspath(root):
        raise ValueError("路径越界")
    pathlib.Path(p).write_bytes(body)
    row["status"] = "ok"
    row["file"] = os.path.basename(p)
    row["oa_channel"] = "cdp-institution"
    row["note"] = tag
    if verbose:
        print(f"  [OK] {os.path.basename(p)} ({len(body)//1024}KB) via={tag}", flush=True)
    return True, row["note"]


def _new_staging_dir(root):
    """本轮专属下载暂存目录（放在 out_dir 内，避免污染用户 Downloads）。"""
    stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}-{time.time_ns() % 1000000}"
    p = _safe_path(root, ".cdp_staging", stamp)
    os.makedirs(p, exist_ok=True)
    return p


def _enable_native_download_capture(ctx, page, staging):
    """持久浏览器（connect_over_cdp 的既有 context）不会把下载交给 Playwright 的
    download 事件：原生下载会直接落到用户 Downloads。这里用 CDP 强制把下载落到
    本轮 staging 目录，再用目录轮询兜底（2026-12-14 实测）。"""
    try:
        sess = ctx.browser.new_browser_cdp_session()
        sess.send("Browser.setDownloadBehavior", {
            "behavior": "allow",
            "downloadPath": os.path.abspath(staging),
            "eventsEnabled": True,
        })
        return sess
    except Exception as e:
        print(f"  [warn] Browser.setDownloadBehavior 失败: {type(e).__name__}", flush=True)
    try:
        sess = ctx.new_cdp_session(page)
        sess.send("Page.setDownloadBehavior", {
            "behavior": "allow",
            "downloadPath": os.path.abspath(staging),
        })
        return sess
    except Exception as e:
        print(f"  [warn] Page.setDownloadBehavior 失败: {type(e).__name__}", flush=True)
    return None


def _scan_completed_download(staging, before, seen):
    """找 staging 中新增且两次采样大小一致的文件（排除 .crdownload）。"""
    try:
        names = os.listdir(staging)
    except OSError:
        return None
    for name in names:
        if name.endswith(".crdownload") or name.endswith(".tmp"):
            continue
        p = os.path.join(staging, name)
        if p in before or not os.path.isfile(p):
            continue
        try:
            sz = os.path.getsize(p)
        except OSError:
            continue
        if sz < 15000:
            continue
        if seen.get(p) == sz:
            return p
        seen[p] = sz
    return None


def _move_into_place(src, dest):
    """Windows 上浏览器可能仍持有句柄：重试 os.replace。"""
    for i in range(20):
        try:
            os.replace(src, dest)
            return True
        except PermissionError:
            time.sleep(0.5)
    return False


def fetch_one(ctx, row, out_dir, verify_wait, verbose=True):
    doi = row.get("doi", "")
    pii = row.get("pii", "")
    if not pii and doi.startswith("10.1016/"):
        meta = crossref_meta(doi)
        pii = pii or meta.get("pii", "")
        for k in ("title", "year", "first_author", "journal"):
            if not row.get(k) and meta.get(k):
                row[k] = meta[k]
        row["pii"] = pii
    title = row.get("title") or doi
    base = safe_name(row.get("year"), row.get("first_author"), title)
    root = os.path.abspath(out_dir)
    try:
        dest = _safe_path(root, base + ".pdf")
    except ValueError as e:
        print(f"  [blocked] {e}", flush=True)
        return False, "path-escape-blocked"
    n = 2
    while os.path.exists(dest):
        dest = _safe_path(root, f"{base}-{n}.pdf")
        n += 1

    # 自动通道优先：Elsevier TDM API（无浏览器）→ PMC/仓储 OA（浏览器/直连）
    auto_notes = []
    try:
        from tdm_fetch import is_elsevier_doi, try_tdm_download
        if is_elsevier_doi(doi):
            ok, note = try_tdm_download(doi, root, row=row, verbose=verbose)
            if ok:
                return True, note
            auto_notes.append("tdm:" + note)
    except Exception as e:
        auto_notes.append(f"tdm:{type(e).__name__}")
        if verbose:
            print(f"  [tdm] {type(e).__name__}: {str(e)[:80]}", flush=True)
    try:
        from oa_fetch import try_oa_download
        ok, note = try_oa_download(ctx, doi, root, row=row, verbose=verbose)
        if ok:
            return True, note
        auto_notes.append("oa:" + note)
    except Exception as e:
        auto_notes.append(f"oa:{type(e).__name__}")
        if verbose:
            print(f"  [oa] {type(e).__name__}: {str(e)[:80]}", flush=True)
    if ctx is None:
        return False, "no-cdp-browser (" + "; ".join(auto_notes) + ")"

    note = ""
    dl_holder = {}
    pdf_resp = []

    def on_download(d):
        dl_holder["dl"] = d

    def on_pdf_response(r):
        try:
            ct = ((r.headers or {}).get("content-type") or "").lower()
            u = r.url or ""
            if "application/pdf" in ct or ".pdf" in u.lower():
                pdf_resp.append({"r": r, "ct": ct, "url": u, "status": r.status})
        except Exception:
            pass

    def _attach_page(p):
        p.on("download", on_download)
        p.on("response", on_pdf_response)

    page = ctx.new_page()
    _attach_page(page)
    page.on("popup", _attach_page)      # target=_blank：新标签页的下载/响应也要接住
    try:
        ctx.on("page", _attach_page)    # 上下文级兜底
    except Exception:
        pass

    # 持久浏览器既有 context 的下载不走 Playwright 事件（实测落用户 Downloads）。
    # 用 CDP 把下载重定向到本轮 staging，再按目录轮询取文件。
    staging = _new_staging_dir(root)
    before = set()
    staged = None
    staged_seen = {}
    cdp_session = _enable_native_download_capture(ctx, page, staging)

    try:
        # 非 Elsevier：交给出版商直链/DOI 落地页，同样走真浏览器
        pdf_url = None
        if doi.startswith("10.1016/"):
            article_page = page
            try:
                page.goto(article_url(doi, pii), timeout=60000, wait_until="commit")
                page.wait_for_timeout(2500)
            except Exception as e:
                # Cloudflare 挑战时 goto 常抛 ERR_CONNECTION_CLOSED/ERR_ABORTED
                if verbose:
                    print(f"  [article] goto {type(e).__name__}（可能 Cloudflare challenge）",
                          flush=True)
            if not _article_ready(page, pii):
                article_page = _wait_for_article(ctx, page, pii, verify_wait, verbose)
                if article_page is None:
                    return False, "human-verification-timeout (文章页 CAPTCHA 未通过)"
            if verbose:
                try:
                    print(f"  [article] institution={has_institution(article_page)} "
                          f"title={article_page.title()[:50]}", flush=True)
                except Exception:
                    pass
            pdf_url = find_pdfft(article_page, pii)
            if not pdf_url:
                note = "no-pdfft-link (可能未登录机构/文章页未加载完)"
                return False, note
        else:
            pdf_url = "https://doi.org/" + doi

        if pdf_url:
            # 导航到 PDF（可能触发 Turnstile 或下载）
            try:
                page.goto(pdf_url, timeout=60000, wait_until="commit")
            except Exception as e:
                # PDF 触发下载时 goto 常抛 ERR_ABORTED，正常
                if verbose:
                    print(f"  [goto] {type(e).__name__}（下载触发时常见）", flush=True)

        # 轮询等待：原生下载文件 / Playwright 下载事件 / 验证通过后跳转
        waited = 0
        prompted = False
        dl_grace = 0
        while waited < verify_wait:
            staged = _scan_completed_download(staging, before, staged_seen)
            if staged:
                break
            if "dl" in dl_holder:
                # Playwright 的 download 事件可能只是 0 字节占位；给原生下载 6s 完成
                if dl_grace >= 6:
                    break
                page.wait_for_timeout(1000)
                waited += 1
                dl_grace += 1
                staged = _scan_completed_download(staging, before, staged_seen)
                if staged:
                    break
                continue
            page.wait_for_timeout(2000)
            waited += 2
            staged = _scan_completed_download(staging, before, staged_seen)
            if staged:
                break
            if is_verify_page(page):
                if not prompted:
                    print("\n  >>> 需要人工验证：请在浏览器窗口里通过 Cloudflare 验证（一次即可）。")
                    print(f"  >>> 脚本会自动等待并通过后继续（已等 {waited}s / 上限 {verify_wait}s）。\n",
                          flush=True)
                    prompted = True
            elif verbose and waited % 10 == 0:
                print(f"  [wait] {waited}s url={page.url[:80]}", flush=True)

        if not staged:
            # 下载可能在轮询结束后才落稳定，再给 8 秒
            deadline = time.time() + 8
            while time.time() < deadline:
                staged = _scan_completed_download(staging, before, staged_seen)
                if staged:
                    break
                page.wait_for_timeout(1000)

        if staged:
            try:
                with open(staged, "rb") as f:
                    head = f.read(2048)
                if not is_pdf(head):
                    _move_into_place(staged, dest + ".badhtml")
                    return False, "not-pdf (native download 可能是验证页/登录页)"
                if not _move_into_place(staged, dest):
                    return False, "native-download-move-failed"
                size = os.path.getsize(dest)
                if size < 15000:
                    return False, f"pdf-too-small ({size}B)"
                row["status"] = "ok"
                row["file"] = os.path.basename(dest)
                row["oa_channel"] = "cdp-institution"
                row["note"] = "native-download-capture"
                if verbose:
                    print(f"  [OK] {os.path.basename(dest)} ({size//1024}KB) "
                          f"via=native-download-capture", flush=True)
                return True, row["note"]
            except Exception as e:
                return False, f"native-download:{type(e).__name__}:{str(e)[:120]}"

        if "dl" not in dl_holder:
            # 响应捕获 fallback：内联渲染时从浏览器网络栈直接取已下载的 PDF 字节。
            u = page.url or ""
            got = None
            for cand in reversed(pdf_resp):        # 最近的优先
                try:
                    b = cand["r"].body()
                except Exception:
                    continue
                if is_pdf(b[:2048] or b""):
                    got = b
                    break
            if got:
                return _save_pdf_bytes(root, os.path.basename(dest), got,
                                       "pdf-response-capture", row, verbose)
            diag = "; ".join(f"{c['status']} {c['ct'] or '?'} ...{c['url'][-44:]}"
                             for c in pdf_resp[-3:]) or "无候选响应"
            if ".pdf" in u.lower() or "sciencedirectassets.com" in u:
                note = f"pdf-inline-rendered-but-body-unavailable (捕获: {diag})"
            else:
                note = f"verify-timeout-or-no-download (url={u[:90]}; 捕获: {diag})"
            if verbose:
                print(f"  [diag] {note}", flush=True)
            return False, note

        dl = dl_holder["dl"]
        dl.save_as(dest)
        with open(dest, "rb") as f:
            head = f.read(2048)
        if not is_pdf(head):
            os.rename(dest, dest + ".badhtml")
            note = "not-pdf (可能是验证页/登录页)"
            return False, note
        size = os.path.getsize(dest)
        if size < 15000:
            note = f"pdf-too-small ({size}B)"
            return False, note
        row["status"] = "ok"
        row["file"] = os.path.basename(dest)
        row["oa_channel"] = "cdp-institution"
        row["note"] = "verified" if prompted else "auto"
        if verbose:
            print(f"  [OK] {os.path.basename(dest)} ({size//1024}KB) via={row['oa_channel']}",
                  flush=True)
        return True, row["note"]
    except Exception as e:
        note = f"cdp:{type(e).__name__}:{str(e)[:120]}"
        return False, note
    finally:
        try:
            page.close()
        except Exception:
            pass
        try:
            if cdp_session:
                cdp_session.detach()
        except Exception:
            pass
        try:
            shutil.rmtree(staging, ignore_errors=True)
        except Exception:
            pass


def load_manifest(path):
    """读 manifest，返回 (rows, fnames)。fnames = 原有全部列 + 补齐 FIELDS 列。"""
    with open(path, encoding="utf-8-sig") as f:
        rdr = csv.DictReader(f)
        fnames = list(rdr.fieldnames or [])
        rows = list(rdr)
    missing = [c for c in FIELDS if c not in fnames]
    fnames += missing
    for r in rows:
        for c in missing:
            r[c] = ""
    return rows, fnames


def save_manifest(rows, path, fnames):
    """按（原有列 ∪ FIELDS）写回，不丢 oa_url / topic 等额外列。"""
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fnames, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fnames})


def main():
    ap = argparse.ArgumentParser(description="CDP 批量下载（人工验证接力）")
    ap.add_argument("--manifest", help="manifest.csv（含 doi 列）")
    ap.add_argument("--dois", help="逗号分隔的 DOI 列表（临时用）")
    ap.add_argument("--out-dir", default="pdfs")
    ap.add_argument("--cdp", default="http://127.0.0.1:9222")
    ap.add_argument("--verify-wait", type=int, default=180,
                    help="等人工过验证的最大秒数（默认 180）")
    ap.add_argument("--max", type=int, default=0,
                    help="本轮篇数上限（0=不限制）")
    ap.add_argument("--only", default="todo", choices=["todo", "all"],
                    help="todo=只跑未成功的（默认，断点续跑）")
    args = ap.parse_args()

    if not args.manifest and not args.dois:
        ap.error("需要 --manifest 或 --dois")

    rows, fnames = [], []
    if args.manifest:
        rows, fnames = load_manifest(args.manifest)
    else:
        for d in [x.strip() for x in args.dois.split(",") if x.strip()]:
            check_doi(d)
            rows.append({"doi": d, "status": "todo", "source": "cli"})
        fnames = list(FIELDS)
    todo = [r for r in rows if args.only == "all" or r.get("status") != "ok"]
    if args.max:
        todo = todo[:args.max]
    os.makedirs(args.out_dir, exist_ok=True)
    if not todo:
        print("没有待下载条目（都已是 ok）。")
        return
    print(f"本轮 {len(todo)} 篇 -> {args.out_dir}", flush=True)

    ok = 0
    remaining = []

    # 阶段 1：无浏览器自动通道（Elsevier TDM API / PMC-OA 直连）
    print("阶段1/2：TDM/PMC-OA 自动通道（无浏览器）", flush=True)
    for i, row in enumerate(todo, 1):
        print(f"[{i}/{len(todo)}] {row['doi']}", flush=True)
        good, note = fetch_one(None, row, args.out_dir, args.verify_wait)
        if good:
            ok += 1
        else:
            row["status"] = "failed"
            row["note"] = note
            remaining.append(row)
            print(f"  [auto-miss] {note[:140]}", flush=True)
        if args.manifest:
            save_manifest(rows, args.manifest, fnames)

    # 阶段 2：浏览器兜底（只处理阶段 1 未命中的条目）
    if remaining:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            print("[warn] 没装 playwright，跳过浏览器兜底（TDM/OA 已尝试）", flush=True)
            remaining = []
    if remaining:
        print(f"\n阶段2/2：浏览器 CDP 兜底（{len(remaining)} 篇）", flush=True)
        with sync_playwright() as pw:
            browser = None
            last_err = None
            for attempt in range(1, 4):
                try:
                    browser = pw.chromium.connect_over_cdp(args.cdp, timeout=120000)
                    break
                except Exception as e:
                    last_err = e
                    print(f"[warn] CDP 连接第 {attempt}/3 次失败: {type(e).__name__}",
                          flush=True)
                    time.sleep(3)
            if browser is None:
                print(f"[warn] 连不上 CDP {args.cdp}: {last_err}；"
                      "这些条目保留为 failed，可稍后重跑", flush=True)
            else:
                ctx = browser.contexts[0] if browser.contexts else browser.new_context()
                for i, row in enumerate(remaining, 1):
                    print(f"[{i}/{len(remaining)}] {row['doi']}", flush=True)
                    good, note = fetch_one(ctx, row, args.out_dir, args.verify_wait)
                    if good:
                        ok += 1
                    else:
                        row["status"] = "failed"
                        row["note"] = note
                        print(f"  [FAIL] {note[:140]}", flush=True)
                    if args.manifest:
                        save_manifest(rows, args.manifest, fnames)
                try:
                    browser.close()
                except Exception:
                    pass

    print(f"\n完成：ok={ok}/{len(todo)}")
    if ok < len(todo):
        print("失败项已写入 manifest 的 status/note 列，重跑本命令会自动只补失败的。")


if __name__ == "__main__":
    main()
