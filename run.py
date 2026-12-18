"""Entry point.

Windows double-click (start.bat) -> pythonw, no console window, system
tray icon (打开看板 / 停止·恢复监控 / 打开日志 / 退出).
`python run.py --no-tray` (or start-debug.bat) -> foreground console mode.
Logs always go to data/app.log (rotating).
"""
import json, logging, os, sys, threading, urllib.request, webbrowser
from logging.handlers import RotatingFileHandler

from app import config
from app.config import DATA
from app.state import VERSION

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


def running_version(port):
    """已在运行实例的版本号；没在运行返回 None，旧版无版本号返回 ""。"""
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/status", timeout=2) as r:
            if r.status != 200:
                return None
            return json.loads(r.read().decode("utf-8")).get("version") or ""
    except Exception:
        return None


def warn_old_version(running):
    msg = (f"检测到旧版程序还在运行（运行中：{running or '旧版·无版本号'}，"
           f"新版：v{VERSION}）。\n\n请先右键托盘图标「退出」旧版，"
           "再双击 start.bat，否则打开的仍是旧版。")
    logging.getLogger("signal-app").warning("%s", msg.replace("\n", " "))
    if sys.platform.startswith("win"):
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, msg, "本地信号看板", 0x30)
        except Exception:
            pass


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
    running = running_version(port)
    if running is not None:
        if running != VERSION:
            warn_old_version(running)
        log.info("程序 v%s 已在运行，打开看板 %s", running or "?", board_url)
        webbrowser.open(board_url)
        return
    log.info("启动 v%s", VERSION)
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
