# -*- coding: utf-8 -*-
"""Elsevier TDM API 下载器（无浏览器、无验证码）。

优先从环境变量 / secrets/api_key.txt 读取 Elsevier API key：
  - ELSEVIER_API_KEY / TDM_ELSEVIER_API_KEY
  - <tool>/secrets/api_key.txt
  - D:/CX/Agent/secrets/api_key.txt  （本机项目级 secrets）
支持行格式：TDM_elsevier <key> / elsevier=<key> / ELSEVIER_API_KEY: <key>

用法：
  python harvester/tdm_fetch.py --dois 10.1016/j.psj.2026.108118 --out-dir pdfs
  python harvester/tdm_fetch.py --manifest corpus/x/manifests/Y.csv --out-dir pdfs
"""
import argparse
import csv
import os
import pathlib
import re
import sys
import time

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cdp_fetch import FIELDS, crossref_meta, safe_name, _safe_path  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]
KEY_NAMES = ("tdm_elsevier", "elsevier", "elsevier_api_key", "tdm_elsevier_api_key")
# Elsevier 常见 DOI 前缀（10.1016 最大；10.3168=JDS，10.1053/1054/1067/1006=旧 WB Saunders/Academic）
ELSEVIER_PREFIXES = ("10.1016/", "10.3168/", "10.1053/", "10.1054/", "10.1067/", "10.1006/")


def is_elsevier_doi(doi):
    return (doi or "").lower().startswith(ELSEVIER_PREFIXES)


def _key_candidates():
    env_file = os.environ.get("HARVESTER_API_KEY_FILE")
    if env_file:
        yield pathlib.Path(env_file)
    sec_dir = os.environ.get("JOURNAL_HARVESTER_SECRETS_DIR")
    if sec_dir:
        yield pathlib.Path(sec_dir) / "api_key.txt"
    yield ROOT / "secrets" / "api_key.txt"
    # 兼容项目布局：<project>/tools/journal-harvester 时，密钥在 <project>/secrets/
    yield ROOT.parent.parent / "secrets" / "api_key.txt"


def load_api_key():
    for env_name in ("ELSEVIER_API_KEY", "TDM_ELSEVIER_API_KEY"):
        v = (os.environ.get(env_name) or "").strip()
        if v:
            return v
    for p in _key_candidates():
        try:
            if not p.is_file():
                continue
            for line in p.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                m = re.match(
                    r"^(TDM_elsevier|elsevier|ELSEVIER_API_KEY|TDM_ELSEVIER_API_KEY)"
                    r"\s*[=: ]\s*(\S+)\s*$", s, re.I)
                if m:
                    return m.group(2)
        except Exception:
            continue
    return ""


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
    return dest, meta


def _request_pdf(url, key):
    """带退避的 TDM 请求。返回 (response|None, error_note)。"""
    last = ""
    for attempt in range(1, 4):
        try:
            r = requests.get(
                url,
                headers={
                    "X-ELS-APIKey": key,
                    "Accept": "application/pdf",
                    "User-Agent": "journal-harvester/1.2 (TDM; +https://github.com/fourlamps-cx/journal-harvester)",
                },
                timeout=120,
            )
        except Exception as e:
            last = f"tdm-net:{type(e).__name__}"
            wait = 5 * attempt
            print(f"  [tdm] {type(e).__name__}，退避 {wait}s（第 {attempt}/3 次）",
                  flush=True)
            time.sleep(wait)
            continue
        if r.status_code == 200:
            return r, ""
        if r.status_code in (429, 500, 502, 503, 504):
            try:
                wait = int(r.headers.get("Retry-After") or (5 * attempt))
            except Exception:
                wait = 5 * attempt
            print(f"  [tdm] HTTP {r.status_code}，退避 {wait}s（第 {attempt}/3 次）",
                  flush=True)
            time.sleep(wait)
            last = f"tdm-http-{r.status_code}"
            continue
        return r, f"tdm-http-{r.status_code}"
    return None, last


def try_tdm_download(doi, out_dir, row=None, verbose=True):
    """返回 (ok, note)。成功时把 PDF 写到 out_dir。不打印 key。"""
    key = load_api_key()
    if not key:
        return False, "no-tdm-key"
    try:
        dest, _ = _dest_for(out_dir, row, doi)
    except Exception as e:
        return False, f"tdm-path:{type(e).__name__}"
    url = f"https://api.elsevier.com/content/article/doi/{doi}?httpAccept=application/pdf"
    r, err = _request_pdf(url, key)
    try:
        time.sleep(float(os.environ.get("TDM_MIN_INTERVAL", "1.5")))
    except Exception:
        time.sleep(1.5)
    if r is None:
        return False, err or "tdm-request-failed"
    if r.status_code != 200:
        return False, err or f"tdm-http-{r.status_code}"
    body = r.content
    if body[:5] != b"%PDF-":
        ctype = (r.headers.get("content-type") or "").lower()
        return False, f"tdm-not-pdf ({ctype}; {len(body)}B)"
    if len(body) < 15000:
        return False, f"tdm-too-small ({len(body)}B)"
    try:
        pathlib.Path(dest).write_bytes(body)
    except Exception as e:
        return False, f"tdm-write:{type(e).__name__}"
    if row is not None:
        row["status"] = "ok"
        row["file"] = os.path.basename(dest)
        row["oa_channel"] = "els-tdm-api"
        row["note"] = "els-tdm-api"
    if verbose:
        print(f"  [OK] {os.path.basename(dest)} ({len(body)//1024}KB) via=els-tdm-api",
              flush=True)
    return True, "els-tdm-api"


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
    ap = argparse.ArgumentParser(description="Elsevier TDM API 下载（无浏览器）")
    ap.add_argument("--manifest", help="manifest.csv（含 doi 列）")
    ap.add_argument("--dois", help="逗号分隔 DOI")
    ap.add_argument("--out-dir", default="pdfs")
    ap.add_argument("--max", type=int, default=0)
    ap.add_argument("--only", default="todo", choices=["todo", "all"])
    args = ap.parse_args()
    if not args.manifest and not args.dois:
        ap.error("需要 --manifest 或 --dois")
    if not load_api_key():
        print("[fatal] 没找到 Elsevier TDM key：设 ELSEVIER_API_KEY 或写 "
              "D:/CX/Agent/secrets/api_key.txt（TDM_elsevier <key>）", flush=True)
        return 2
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
    print(f"TDM 本轮 {len(todo)} 篇 -> {args.out_dir}", flush=True)

    ok = 0
    for i, row in enumerate(todo, 1):
        doi = (row.get("doi") or "").strip()
        print(f"[{i}/{len(todo)}] {doi}", flush=True)
        good, note = try_tdm_download(doi, args.out_dir, row=row)
        if good:
            ok += 1
        else:
            row["status"] = "failed"
            row["note"] = note
            print(f"  [FAIL] {note[:140]}", flush=True)
        if args.manifest:
            _save_manifest(rows, args.manifest, fnames)
        time.sleep(0.2)
    print(f"\n完成：ok={ok}/{len(todo)}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
