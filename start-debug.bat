@echo off
chcp 65001 >nul
cd /d %~dp0
rem 调试版：前台窗口运行，日志直接显示，Ctrl+C 停止。日常请用 start.bat（托盘无窗口）。
if not exist venv (
  echo 首次运行：创建虚拟环境并安装依赖，请稍等...
  python -m venv venv
  if errorlevel 1 (
    echo 创建虚拟环境失败：请确认已安装 Python 3.10+ 且勾选了加入 PATH。
    pause
    exit /b 1
  )
)
venv\Scripts\python -c "import fastapi, uvicorn, httpx, telethon" >nul 2>nul
if errorlevel 1 (
  echo 安装依赖中，请稍等...
  venv\Scripts\python -m pip install -r requirements.txt
  if errorlevel 1 (
    echo 依赖安装失败：请检查网络/代理后重试。
    pause
    exit /b 1
  )
)
venv\Scripts\python run.py --no-tray
pause
