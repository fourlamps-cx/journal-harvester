# -*- coding: utf-8 -*-
"""按通道统计 manifest 成功率，并导出仍失败 DOI 清单。

用法：
  python harvester/channel_report.py --manifests corpus/<task>/manifests --out-dir reports
"""
import argparse
import collections
import csv
import glob
import os
import sys


def channel_of(row):
    """把 oa_channel / note 归一到可读通道名。"""
    if row.get("status") == "ok":
        c = (row.get("oa_channel") or "").strip().lower()
        if c.startswith("els-tdm"):
            return "TDM"
        if c.startswith("pmc-oa"):
            return "PMC/OA"
        if c.startswith("cdp") or "native-download" in c:
            return "CDP"
        if (c in ("unpaywall", "epmc-pdf", "openalex-pre")
                or c.startswith("direct-")):
            return "legacy-OA"
        if c:
            return c
        return "(ok-no-channel)"
    note = (row.get("note") or "").strip().lower()
    if "tdm-" in note or note == "no-tdm-key" or note.startswith("els-tdm"):
        return "TDM"
    if any(k in note for k in ("no-oa-repository", "oa-repository", "pmc-oa",
                               "oa-path", "browser-dl")):
        return "PMC/OA"
    if any(k in note for k in ("cdp-", "human-verification", "verify-timeout",
                               "no-pdfft", "not-pdf", "pdf-inline")):
        return "CDP"
    if any(k in note for k in ("epmc", "unpaywall", "direct-", "openalex", "landing=")):
        return "legacy-OA"
    if note:
        return "other"
    return "(no-channel)"


def main():
    ap = argparse.ArgumentParser(description="按通道统计 manifest 成功率")
    ap.add_argument("--manifests", required=True, help="manifest 目录")
    ap.add_argument("--out-dir", default="reports")
    args = ap.parse_args()
    os.makedirs(args.out_dir, exist_ok=True)

    status = collections.Counter()
    channels = collections.Counter()
    attempted = collections.Counter()
    failed_rows = []
    pending = 0
    total = 0
    files = sorted(glob.glob(os.path.join(args.manifests, "*.csv")))
    for p in files:
        jname = os.path.splitext(os.path.basename(p))[0]
        with open(p, encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                total += 1
                st = (row.get("status") or "(blank)").strip()
                status[st] += 1
                ch = channel_of(row)
                if st == "ok":
                    channels[ch] += 1
                elif st in ("failed", "paywalled"):
                    attempted[ch] += 1
                    failed_rows.append({
                        "journal": jname,
                        "doi": row.get("doi", ""),
                        "year": row.get("year", ""),
                        "status": st,
                        "channel": ch,
                        "note": (row.get("note") or "")[:300],
                    })
                elif st in ("pending", "(blank)"):
                    pending += 1

    lines = []
    lines.append("# journal-harvester 通道成功率报告\n")
    lines.append(f"- manifest 文件：{len(files)}")
    lines.append(f"- 总行数：{total}")
    lines.append(f"- 状态：{dict(status)}")
    lines.append(f"- 待处理：{pending}\n")
    lines.append("## 成功通道分布\n")
    lines.append("| 通道 | ok 数 | 占比(ok) | 失败/付费墙 | 成功率(ok/(ok+失败)) |")
    lines.append("|---|---:|---:|---:|---:|")
    all_ok = sum(channels.values()) or 1
    for ch, n in channels.most_common():
        fail = attempted.get(ch, 0)
        rate = n / (n + fail) if (n + fail) else 0
        lines.append(f"| {ch} | {n} | {n/all_ok*100:.1f}% | {fail} | {rate*100:.1f}% |")
    # 只有失败尝试、没有 ok 的通道也列出
    for ch, n in attempted.most_common():
        if ch not in channels:
            lines.append(f"| {ch} | 0 | 0.0% | {n} | 0.0% |")
    lines.append("\n## 仍失败/付费墙 DOI\n")
    lines.append(f"共 {len(failed_rows)} 条，完整清单见 `failed_dois.csv`。\n")
    lines.append("| 期刊 | DOI | 状态 | 通道 | note |")
    lines.append("|---|---|---|---|---|")
    for r in failed_rows[:200]:
        lines.append(f"| {r['journal']} | {r['doi']} | {r['status']} | {r['channel']} | {r['note']} |")
    if len(failed_rows) > 200:
        lines.append(f"\n（仅显示前 200 条，完整 {len(failed_rows)} 条见 CSV）\n")

    md = os.path.join(args.out_dir, "channel_report.md")
    with open(md, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    csv_path = os.path.join(args.out_dir, "failed_dois.csv")
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=["journal", "doi", "year", "status", "channel", "note"])
        w.writeheader()
        w.writerows(failed_rows)
    print(f"[ok] {md}")
    print(f"[ok] {csv_path}  ({len(failed_rows)} failed/paywalled)")
    print(f"total={total} status={dict(status)} ok_channels={dict(channels)}")


if __name__ == "__main__":
    sys.exit(main())
