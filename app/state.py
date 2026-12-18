"""Runtime status + SSE broadcast + monitor pause switch."""
import asyncio, time

status = {
    "tg": {"state": "未登录", "detail": "", "last_signal": None},
    "kol": {"state": "未登录", "detail": "", "last_signal": None},
    "monitor": {"paused": False},
}
_subscribers = set()


def set_status(src, state, detail=""):
    status[src]["state"] = state
    status[src]["detail"] = detail


def mark_signal(src):
    status[src]["last_signal"] = time.time()


def is_paused():
    return bool(status["monitor"]["paused"])


def set_paused(paused: bool):
    status["monitor"]["paused"] = bool(paused)
    if paused:
        for src in ("tg", "kol"):
            if status[src]["state"] == "已连接":
                set_status(src, "已暂停", "托盘菜单恢复监控后继续")
    else:
        for src in ("tg", "kol"):
            if status[src]["state"] == "已暂停":
                set_status(src, "已连接", "")
    broadcast("refresh", {})
    return status["monitor"]["paused"]


def subscribe():
    q = asyncio.Queue()
    _subscribers.add(q)
    return q


def unsubscribe(q):
    _subscribers.discard(q)


def broadcast(event, data):
    for q in list(_subscribers):
        q.put_nowait({"event": event, "data": data})
