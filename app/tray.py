"""System-tray mode (Windows): no console window, tray icon with menu.

Menu: 打开看板 / 停止监控|恢复监控 / 打开日志 / 退出.
On non-Windows or when pystray/Pillow are unavailable, run.py falls back
to plain foreground mode.
"""
import logging, os, sys, webbrowser
from . import state
from .config import DATA

log = logging.getLogger("signal-app.tray")
LOG_PATH = os.path.join(DATA, "app.log")


def available() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import pystray  # noqa: F401
        from PIL import Image  # noqa: F401
        return True
    except Exception as e:
        log.warning("托盘不可用，降级前台运行: %s", e)
        return False


def menu_spec(on_open_board, on_toggle_monitor, on_open_log, on_exit):
    """Pure menu description: [(label_or_callable, callback, is_default)].
    Kept pystray-free so it is unit-testable headless."""
    def monitor_label(_item=None):
        return "恢复监控" if state.is_paused() else "停止监控"
    return [
        ("打开看板", on_open_board, True),
        (monitor_label, on_toggle_monitor, False),
        ("打开日志", on_open_log, False),
        ("退出", on_exit, False),
    ]


def make_icon_image():
    """Draw a simple signal-bars icon with Pillow (no asset files needed)."""
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 21, 41, 255))
    d = ImageDraw.Draw(img)
    bars = [(10, 40), (24, 30), (38, 20), (52, 10)]
    for x, top in bars:
        d.rectangle([x, top, x + 8, 54], fill=(82, 196, 26, 255))
    d.line([(8, 44), (24, 32), (38, 36), (56, 14)], fill=(255, 255, 255, 255),
           width=4)
    return img


def open_log():
    try:
        if sys.platform == "win32":
            os.startfile(LOG_PATH)          # noqa: S606 - local log file
        else:
            webbrowser.open("file://" + LOG_PATH)
    except Exception as e:
        log.warning("打开日志失败: %s", e)


def run_tray(board_url, on_exit):
    """Blocking tray loop (call from main thread). on_exit: clean shutdown."""
    import pystray

    def _open(_icon=None, _item=None):
        webbrowser.open(board_url)

    def _toggle(icon=None, _item=None):
        state.set_paused(not state.is_paused())
        log.info("监控%s", "已暂停" if state.is_paused() else "已恢复")
        if icon is not None:
            icon.update_menu()

    def _log(_icon=None, _item=None):
        open_log()

    def _exit(icon=None, _item=None):
        log.info("托盘退出")
        if icon is not None:
            icon.stop()
        on_exit()

    items = []
    for label, cb, is_default in menu_spec(_open, _toggle, _log, _exit):
        items.append(pystray.MenuItem(label, cb, default=is_default))
    icon = pystray.Icon("本地信号看板", make_icon_image(),
                        "本地信号看板", pystray.Menu(*items))
    icon.run()
