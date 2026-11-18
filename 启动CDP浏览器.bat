@echo off
chcp 65001 >nul
REM ============================================================
REM 一键启动「持久 CDP 浏览器」—— 批量下载文献专用
REM 双击运行即可。浏览器窗口会一直开着，请勿关闭（登录态/验证态的载体）。
REM Edge/Chrome 都支持：脚本自动探测（优先 Edge，找不到自动改用 Chrome）。
REM ============================================================

set "SCRIPT=%~dp0harvester\start_cdp_browser.py"

where python >nul 2>nul
if errorlevel 1 (
  echo [错误] 没找到 python（需要 Python 3.11+，安装时勾选 Add to PATH）。
  pause
  exit /b 1
)

echo [1/2] 启动持久 CDP 浏览器（自动探测 Edge/Chrome，独立 profile）...
python "%SCRIPT%" --url https://www.sciencedirect.com
if errorlevel 1 (
  echo [错误] 浏览器启动失败。Chrome 用户可手动指定：
echo        python harvester\start_cdp_browser.py --browser chrome
  pause
  exit /b 1
)

echo.
echo 完成。请在弹出的浏览器窗口里：
echo   1) 确认显示机构订阅（如 Brought to you by: 你的大学机构名）
echo   2) 若批量下载 Elsevier 文献时弹出 Cloudflare 验证，手动点一次即可
echo      （验证 cookie 会留在这个 profile，之后批量下载通常不再拦）
echo.
echo 然后在终端运行 harvest cdp 即可开始批量下载。
echo.
pause
