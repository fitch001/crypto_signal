"""Windows toast notifications for new signals.

Uses windows-toasts on Windows; silently no-ops elsewhere (Linux/macOS
self-test, headless) so the board never breaks because of notifications.
Clicking the toast opens the board in the default browser.
"""
import logging, sys, threading, time, webbrowser

log = logging.getLogger("signal-app.notify")

FRESH_SECS = 20 * 60          # only toast signals this fresh (no startup/catch-up flood)
_toaster = None
_lock = threading.Lock()
_notified = set()             # signal ids already toasted this run


def _get_toaster():
    global _toaster
    if _toaster is not None:
        return _toaster
    from windows_toasts import InteractableWindowsToaster
    _toaster = InteractableWindowsToaster("本地信号看板")
    return _toaster


def available() -> bool:
    return sys.platform == "win32"


def _fmt_levels(sig):
    def fmt(x):
        if x is None or x == []:
            return "未提供"
        return " / ".join(str(v) for v in x) if isinstance(x, list) else str(x)
    return (f"入场 {fmt(sig.get('entry'))} · 止损 {fmt(sig.get('sl'))}"
            f" · 止盈 {fmt(sig.get('tp'))}")


def build_text(sig, verdict=""):
    """(title, body) for a signal toast. Pure function, unit-testable."""
    direction = {"long": "做多", "short": "做空"}.get(sig.get("direction"), "")
    src = {"tg": "TG", "safextm": "SafeXTM"}.get(sig.get("source"), "观潮")
    coin = sig.get("coin") or "币种见原文"
    title = f"新信号 {src} · {coin} {direction}".strip()
    if verdict:
        title += f" · AI {verdict}"
    body = f"{sig.get('source_name') or ''}\n{_fmt_levels(sig)}"
    raw = (sig.get("raw_text") or "").strip().replace("\n", " ")
    if raw and not sig.get("entry"):
        body = f"{sig.get('source_name') or ''}\n{raw[:120]}"
    return title, body


def should_notify(cfg, sig, phase, verdict=""):
    """Decide whether to toast. phase: 'new' (just inserted) or
    'analyzed' (AI verdict ready). Pure function, unit-testable."""
    if not cfg.get("notify_enabled", True):
        return False
    if sig.get("id") in _notified:
        return False
    if time.time() - (sig.get("signal_time") or 0) > FRESH_SECS:
        return False
    mode = cfg.get("notify_mode") or "all"
    if mode == "feasible":
        # Wait for the AI verdict; if analysis will never run
        # (unconfigured / auto-analyze off) fall back to immediate toast
        # so signals are not silently swallowed.
        if phase == "new":
            return not (cfg.get("llm_auto_analyze") and cfg.get("llm_base_url")
                        and cfg.get("llm_model"))
        return verdict in ("可行", "谨慎可行")
    return phase == "new"


def show(sig, board_url, verdict=""):
    """Show toast (blocking-ish, call via asyncio.to_thread). Never raises."""
    if not available():
        return False
    with _lock:
        if sig.get("id") in _notified:
            return False
        _notified.add(sig.get("id"))
    try:
        from windows_toasts import Toast
        title, body = build_text(sig, verdict)
        toast = Toast()
        toast.text_fields = [title, body]
        toast.on_activated = lambda _args: webbrowser.open(board_url)
        _get_toaster().show_toast(toast)
        return True
    except Exception as e:                      # never break the pipeline
        log.warning("Windows 通知失败: %s", e)
        return False
