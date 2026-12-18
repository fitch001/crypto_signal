@echo off
chcp 65001 >nul
cd /d %~dp0
if not exist venv (
  echo 首次运行：创建虚拟环境并安装依赖，请稍等...
  python -m venv venv
  if errorlevel 1 (
    echo 创建虚拟环境失败：请确认已安装 Python 3.10+ 且勾选了加入 PATH。
    pause
    exit /b 1
  )
)
venv\Scripts\python -c "import fastapi, uvicorn, httpx, telethon, websockets, pystray, PIL, windows_toasts" >nul 2>nul
if errorlevel 1 (
  echo 安装依赖中，请稍等...
  venv\Scripts\python -m pip install -r requirements.txt
  if errorlevel 1 (
    echo 依赖安装失败：请检查网络/代理后重新双击 start.bat。
    pause
    exit /b 1
  )
)
rem 无窗口启动：托盘图标运行，浏览器自动打开看板，本窗口随即关闭
start "" venv\Scripts\pythonw.exe run.py
exit
