"""Entry point.

Windows double-click (start.bat) -> pythonw, no console window, system
tray icon (打开看板 / 停止·恢复监控 / 打开日志 / 退出).
`python run.py --no-tray` (or start-debug.bat) -> foreground console mode.
Logs always go to data/app.log (rotating).
"""
import logging, os, sys, threading, urllib.request, webbrowser
from logging.handlers import RotatingFileHandler

from app import config
from app.config import DATA

LOG_PATH = os.path.join(DATA, "app.log")


def setup_logging():
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = RotatingFileHandler(LOG_PATH, maxBytes=2 * 1024 * 1024,
                             backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if sys.stdout is not None:          # pythonw has no stdout
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        root.addHandler(sh)


def already_running(port):
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/status", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def make_server(cfg):
    import uvicorn
    host = "0.0.0.0" if cfg.get("lan_enabled") else "127.0.0.1"
    # log_config=None: uvicorn must not write to stdout (absent under pythonw)
    return uvicorn.Server(uvicorn.Config(
        "app.main:app", host=host, port=int(cfg["port"]),
        log_config=None, access_log=False))


def main():
    setup_logging()
    log = logging.getLogger("signal-app")
    cfg = config.load()
    port = int(cfg["port"])
    board_url = f"http://127.0.0.1:{port}"
    if already_running(port):
        log.info("程序已在运行，打开看板 %s", board_url)
        webbrowser.open(board_url)
        return
    server = make_server(cfg)
    no_tray = "--no-tray" in sys.argv
    from app import tray
    if not no_tray and tray.available():
        thread = threading.Thread(target=server.run, daemon=True,
                                  name="uvicorn")
        thread.start()
        threading.Timer(1.5, webbrowser.open, args=(board_url,)).start()
        log.info("托盘模式启动: %s", board_url)

        def on_exit():
            server.should_exit = True
            thread.join(timeout=10)
            log.info("已退出")
            os._exit(0)                 # tray loop already stopped

        tray.run_tray(board_url, on_exit)
    else:
        log.info("前台模式启动: %s", board_url)
        if sys.stdout is not None:
            print(f"本地信号看板: {board_url}（Ctrl+C 停止）")
        threading.Timer(1.5, webbrowser.open, args=(board_url,)).start()
        server.run()


if __name__ == "__main__":
    main()
