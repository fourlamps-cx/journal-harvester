# -*- coding: utf-8 -*-
"""PMC / 仓储 OA 自动下载器（浏览器下载，无验证码）。

优先级：Unpaywall 的 repository 副本 → PMC 副本（www.ncbi.nlm.nih.gov/pmc/.../pdf）
→ OpenAlex 的 PMC 记录。只走合法 OA/仓储副本，不碰出版商付费墙。
"""
import argparse
import csv
import os
import pathlib
import re
import sys
import time
import urllib.parse

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cdp_fetch import FIELDS, crossref_meta, safe_name, _safe_path  # noqa: E402

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36 Edg/158.0.0.0")


def _pmc_id_from_text(text):
    m = re.search(r"PMC(\d+)", text or "", re.I)
    return m.group(1) if m else ""


def _pmc_urls(pmcid):
    if not pmcid:
        return []
    return [
        f"https://www.ncbi.nlm.nih.gov/pmc/articles/PMC{pmcid}/pdf/main.pdf",
        f"https://pmc.ncbi.nlm.nih.gov/articles/PMC{pmcid}/pdf/main.pdf",
    ]


def _unpaywall_candidates(doi):
    email = (os.environ.get("UNPAYWALL_EMAIL") or "").strip()
    if not email:
        return []
    try:
        r = requests.get(
            f"https://api.unpaywall.org/v2/{urllib.parse.quote(doi, safe='/')}",
            params={"email": email},
            timeout=30,
            headers={"User-Agent": UA},
        )
        if r.status_code != 200:
            return []
        data = r.json()
    except Exception:
        return []
    locs = []
    for loc in (data.get("oa_locations") or []):
        if not isinstance(loc, dict):
            continue
        if (loc.get("host_type") or "").lower() == "repository":
            locs.append(loc)
    best = data.get("best_oa_location")
    if isinstance(best, dict) and (best.get("host_type") or "").lower() == "repository":
        locs.insert(0, best)
    urls = []
    for loc in locs:
        u = loc.get("url_for_pdf") or loc.get("url")
        pmcid = _pmc_id_from_text(
            " ".join(str(loc.get(k) or "") for k in ("pmh_id", "url", "url_for_pdf",
                                                     "url_for_landing_page")))
        if pmcid:
            urls += _pmc_urls(pmcid)
        if u:
            urls.append(u)
    return urls


def _openalex_candidates(doi):
    try:
        r = requests.get(
            f"https://api.openalex.org/works/https://doi.org/{doi}",
            timeout=30,
            headers={"User-Agent": UA},
        )
        if r.status_code != 200:
            return []
        data = r.json()
    except Exception:
        return []
    urls = []
    pmcid = _pmc_id_from_text(str((data.get("ids") or {}).get("pmcid") or ""))
    urls += _pmc_urls(pmcid)
    for loc in (data.get("locations") or []):
        if not isinstance(loc, dict):
            continue
        if (loc.get("source") or {}).get("display_name") == "PubMed Central":
            urls += _pmc_urls(_pmc_id_from_text(str(loc.get("landing_page_url") or "")))
        if loc.get("pdf_url"):
            urls.append(loc["pdf_url"])
    return urls


def _candidates(doi):
    out = []
    for u in _unpaywall_candidates(doi) + _openalex_candidates(doi):
        if u and u not in out:
            out.append(u)
    return out


def _dest_for(root, row, doi):
    # 有 manifest 题名时不再请求 Crossref（批量时省一半请求，也避开 Crossref 限流）
    need_meta = not (row and (row.get("title") or "").strip())
    meta = crossref_meta(doi) if need_meta else {}
    if row is not None:
        for k in ("title", "year", "first_author", "journal", "pii"):
            if not row.get(k) and meta.get(k):
                row[k] = meta[k]
    base = safe_name(
        (row or {}).get("year") or meta.get("year"),
        (row or {}).get("first_author") or meta.get("first_author"),
        (row or {}).get("title") or meta.get("title") or doi.replace("/", "_"),
    )
    root = os.path.abspath(str(root))
    dest = _safe_path(root, base + ".pdf")
    n = 2
    while os.path.exists(dest):
        dest = _safe_path(root, f"{base}-{n}.pdf")
        n += 1
    return dest


def _save_pdf(dest, body):
    if len(body) < 15000 or body[:5] != b"%PDF-":
        return False
    pathlib.Path(dest).write_bytes(body)
    return True


def _browser_download(ctx, url, dest, timeout=90):
    page = ctx.new_page()
    try:
        with page.expect_download(timeout=timeout * 1000) as di:
            try:
                page.goto(url, timeout=timeout * 1000, wait_until="commit")
            except Exception:
                pass
        d = di.value
        if d.failure():
            return False, f"browser-dl-fail:{d.failure()}"
        d.save_as(dest)
        if not os.path.exists(dest):
            return False, "browser-dl-no-file"
        with open(dest, "rb") as f:
            head = f.read(2048)
        if head[:5] != b"%PDF-":
            try:
                os.replace(dest, dest + ".badhtml")
            except Exception:
                pass
            return False, "browser-dl-not-pdf"
        return True, "pmc-oa"
    except Exception as e:
        return False, f"browser:{type(e).__name__}"
    finally:
        try:
            page.close()
        except Exception:
            pass


def try_oa_download(ctx, doi, out_dir, row=None, verbose=True):
    """优先从 Unpaywall/OpenAlex 的 PMC/仓储副本下载。返回 (ok, note)。"""
    urls = _candidates(doi)
    if not urls:
        return False, "no-oa-repository-copy"
    try:
        dest = _dest_for(out_dir, row, doi)
    except Exception as e:
        return False, f"oa-path:{type(e).__name__}"
    for u in urls:
        # 1) 直连（有些仓储允许）
        try:
            r = requests.get(u, timeout=45, headers={"User-Agent": UA},
                             allow_redirects=True)
            if r.status_code == 200 and _save_pdf(dest, r.content):
                if row is not None:
                    row["status"] = "ok"
                    row["file"] = os.path.basename(dest)
                    row["oa_channel"] = "pmc-oa"
                    row["note"] = "pmc-oa-direct"
                if verbose:
                    print(f"  [OK] {os.path.basename(dest)} ({len(r.content)//1024}KB) "
                          f"via=pmc-oa-direct", flush=True)
                return True, "pmc-oa-direct"
        except Exception:
            pass
        # 2) 浏览器下载（PMC 直连常被 WAF 拦，浏览器可下）
        if ctx is not None:
            try:
                ok, note = _browser_download(ctx, u, dest)
            except Exception as e:
                ok, note = False, f"browser:{type(e).__name__}"
            if ok:
                if row is not None:
                    row["status"] = "ok"
                    row["file"] = os.path.basename(dest)
                    row["oa_channel"] = note
                    row["note"] = note
                if verbose:
                    print(f"  [OK] {os.path.basename(dest)} via={note}", flush=True)
                return True, note
    return False, "oa-repository-download-failed"


def _load_manifest(path):
    with open(path, encoding="utf-8-sig") as f:
        rdr = csv.DictReader(f)
        fnames = list(rdr.fieldnames or [])
        rows = list(rdr)
    missing = [c for c in FIELDS if c not in fnames]
    fnames += missing
    for r in rows:
        for c in missing:
            r.setdefault(c, "")
    return rows, fnames


def _save_manifest(rows, path, fnames):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fnames, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fnames})


def main():
    ap = argparse.ArgumentParser(description="PMC/仓储 OA 自动下载（浏览器）")
    ap.add_argument("--manifest", help="manifest.csv（含 doi 列）")
    ap.add_argument("--dois", help="逗号分隔 DOI")
    ap.add_argument("--out-dir", default="pdfs")
    ap.add_argument("--cdp", default="http://127.0.0.1:9222")
    ap.add_argument("--max", type=int, default=0)
    ap.add_argument("--only", default="todo", choices=["todo", "all"])
    args = ap.parse_args()
    if not args.manifest and not args.dois:
        ap.error("需要 --manifest 或 --dois")
    os.makedirs(args.out_dir, exist_ok=True)
    rows, fnames = [], []
    if args.manifest:
        rows, fnames = _load_manifest(args.manifest)
        todo = [r for r in rows if args.only == "all" or r.get("status") != "ok"]
    else:
        rows = [{"doi": d.strip(), "status": "todo"}
                for d in args.dois.split(",") if d.strip()]
        fnames = list(FIELDS)
        todo = rows
    if args.max:
        todo = todo[:args.max]
    print(f"OA 本轮 {len(todo)} 篇 -> {args.out_dir}", flush=True)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("[fatal] 需要 playwright", flush=True)
        return 2

    ok = 0
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.connect_over_cdp(args.cdp, timeout=120000)
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        except Exception as e:
            print(f"[fatal] 连不上 CDP {args.cdp}: {type(e).__name__}", flush=True)
            return 2
        for i, row in enumerate(todo, 1):
            doi = (row.get("doi") or "").strip()
            print(f"[{i}/{len(todo)}] {doi}", flush=True)
            good, note = try_oa_download(ctx, doi, args.out_dir, row=row)
            if good:
                ok += 1
            else:
                row["status"] = "failed"
                row["note"] = note
                print(f"  [FAIL] {note[:140]}", flush=True)
            if args.manifest:
                _save_manifest(rows, args.manifest, fnames)
            time.sleep(0.2)
        try:
            browser.close()
        except Exception:
            pass
    print(f"\n完成：ok={ok}/{len(todo)}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
