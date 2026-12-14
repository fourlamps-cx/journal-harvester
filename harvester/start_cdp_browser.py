# -*- coding: utf-8 -*-
r"""一键启动「持久 CDP 浏览器」——给批量下载用的专用浏览器实例。

为什么需要它（这些是实测踩过的坑）：
  1. 默认 profile 开不了 CDP（Chrome/Edge 136+ 的硬限制），必须独立 user-data-dir。
  2. 从终端/后台任务里直接 spawn 浏览器，父进程退出时子进程容易被回收，
     CDP 端口随之消失 —— 所以这里用 Windows 的 DETACHED_PROCESS 让浏览器
     **脱离父进程生命周期**，实现「启动一次、长期常驻」。
  3. 本机可能只有 Edge 没有 Chrome（或反过来），自动探测，不写死路径。
  4. 端口已开就复用，不重复起实例（避免多抢 9222）。
  5. 默认禁用浏览器扩展：uBlock Origin 等会拦截 challenges.cloudflare.com 的
     Turnstile，页面只显示「浏览器扩展或网络配置不兼容」，人工验证永远过不去。
     需要扩展时加 --keep-extensions。

用法：
  python start_cdp_browser.py                       # 默认 Edge + 9222 + 内置 profile
  python start_cdp_browser.py --port 9223
  python start_cdp_browser.py --browser chrome
  python start_cdp_browser.py --profile D:\some\profile
  python start_cdp_browser.py --url https://...     # 启动后顺带打开一个页面（预热用）
  python start_cdp_browser.py --keep-extensions     # 保留扩展（默认禁用）

启动后：
  - 浏览器窗口会一直开着（这是「持久登录态 + 已过验证 cookie」的载体，别关）。
  - 输出 CDP 地址，供下载脚本 attach。
  - 想彻底结束：关掉那个浏览器窗口即可。
"""
import argparse
import os
import shutil
import subprocess
import sys
import time
import urllib.request

DEFAULT_PROFILE = os.path.join(
    os.path.expanduser("~"), ".cdp_harvester_profile"
)

# 常见安装路径（Windows），按优先级
BROWSER_CANDIDATES = {
    "edge": [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ],
    "chrome": [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.join(os.path.expanduser("~"),
                     r"AppData\Local\Google\Chrome\Application\chrome.exe"),
    ],
}


def find_browser(prefer):
    if prefer == "auto":
        order = ["edge", "chrome"]
    else:
        order = [prefer] + [b for b in ("edge", "chrome") if b != prefer]
    for name in order:
        for p in BROWSER_CANDIDATES[name]:
            if os.path.isfile(p):
                return name, p
    return None, None


def force_pdf_download(profile):
    """写入 Chromium 原生偏好 plugins.always_open_pdf_externally=true
    （= 浏览器设置「下载 PDF 而非自动打开」）：导航 PDF 触发下载事件而非内联渲染，
    下载脚本才能抓到文件（2026-11-19 实测：内置阅读器消费 body，CDP 拿不到字节）。
    只写模块常量 DEFAULT_PROFILE（小组都用默认 profile）；浏览器运行中文件被锁，跳过。"""
    if os.path.realpath(profile) != os.path.realpath(DEFAULT_PROFILE):
        print("[skip] 非默认 profile，跳过 PDF 下载偏好写入（可在浏览器设置里手动开）。")
        return
    import json
    import pathlib
    pfile = pathlib.Path(DEFAULT_PROFILE) / "Default" / "Preferences"
    try:
        prefs = json.loads(pfile.read_text(encoding="utf-8"))
    except Exception:
        prefs = {}
    pfile.parent.mkdir(parents=True, exist_ok=True)
    plugs = prefs.setdefault("plugins", {})
    if plugs.get("always_open_pdf_externally") is not True:
        plugs["always_open_pdf_externally"] = True
        pfile.write_text(json.dumps(prefs, ensure_ascii=False), encoding="utf-8")


def cdp_alive(port, timeout=2):
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/json/version", timeout=timeout
        ) as r:
            return r.status == 200
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser(description="启动持久 CDP 浏览器")
    ap.add_argument("--port", type=int, default=9222)
    ap.add_argument("--browser", choices=["edge", "chrome", "auto"], default="auto")
    ap.add_argument("--profile", default=DEFAULT_PROFILE)
    ap.add_argument("--url", default="about:blank",
                    help="启动后打开的页面（可传目标站做预热）")
    ap.add_argument("--force", action="store_true",
                    help="即使端口已开也另起（一般不用）")
    ap.add_argument("--keep-extensions", action="store_true",
                    help="保留浏览器扩展（默认禁用；uBlock 等扩展会拦截 Cloudflare Turnstile，"
                         "导致验证页永远过不去）")
    args = ap.parse_args()

    if cdp_alive(args.port) and not args.force:
        print(f"[reuse] 端口 {args.port} 已有 CDP 浏览器在跑，直接复用。")
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{args.port}/json/version", timeout=3
            ) as r:
                import json
                info = json.load(r)
            print("  Browser:", info.get("Browser"))
        except Exception:
            pass
        print(f"CDP=http://127.0.0.1:{args.port}")
        return 0

    name, exe = find_browser(args.browser)
    if not exe:
        print("[fatal] 找不到 Edge/Chrome 可执行文件，请用 --browser 指定或检查安装。")
        return 2

    os.makedirs(args.profile, exist_ok=True)
    force_pdf_download(args.profile)
    flags = [
        exe,
        f"--remote-debugging-port={args.port}",
        f"--user-data-dir={args.profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--new-window",
    ]
    # 默认禁用扩展：实测 uBlock Origin 等会拦住 challenges.cloudflare.com 的
    # Turnstile 组件，页面只显示「浏览器扩展或网络配置不兼容」，验证永远过不去。
    if not args.keep_extensions:
        flags += [
            "--disable-extensions",
            "--disable-component-extensions-with-background-pages",
        ]
    flags.append(args.url)

    # 关键：DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    # 让浏览器脱离本脚本的父进程组，脚本退出后浏览器继续常驻、CDP 不断。
    creationflags = 0
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x8)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
        )
        # 完全隐藏控制台窗口（GUI 浏览器本身仍会显示窗口）
        creationflags |= getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    print(f"[launch] browser={name} exe={exe}")
    print(f"[launch] profile={args.profile}")
    print(f"[launch] port={args.port} url={args.url}")
    try:
        subprocess.Popen(
            flags, creationflags=creationflags,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True,
        )
    except Exception as e:
        print(f"[fatal] 启动失败: {e}")
        return 3

    # 等端口就绪
    for i in range(20):
        if cdp_alive(args.port):
            print(f"[ok] CDP 就绪（{i * 0.5:.1f}s）")
            print(f"CDP=http://127.0.0.1:{args.port}")
            return 0
        time.sleep(0.5)

    print("[warn] 端口暂未就绪；浏览器可能仍在启动，稍后重试本命令（会复用）。")
    print(f"CDP=http://127.0.0.1:{args.port}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
