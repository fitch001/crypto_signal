"""Runtime status + SSE broadcast + monitor pause switch + TG diagnostics."""
import asyncio, time

VERSION = "4.45"

status = {
    "version": VERSION,
    "tg": {"state": "未登录", "detail": "", "last_signal": None},
    "webmon": {"state": "未连接", "detail": "等浏览器脚本心跳",
               "last_signal": None, "last_seen": None, "received": 0,
               "recent": [], "last_result": ""},
    "kol": {"state": "未登录", "detail": "", "last_signal": None,
            "cookie_source": "", "last_login_at": None, "nickname": "",
            "diag": ""},
    # 三家行情流（WebSocket 最新价）；某家断开时该家币种 20 秒 REST 兜底
    "feeds": {src: {"state": "待订阅", "detail": "", "symbols": 0,
                    "connected": False}
              for src in ("币安", "欧易", "Bitget")},
    # 顶栏汇总（feed._set_feed 维护）
    "feed": {"state": "待订阅", "detail": "", "symbols": 0,
             "connected": False, "venues": {}},
    "monitor": {"paused": False},
    # TG 信号识别模式：ai=大模型语义识别 / regex=正则回退（界面明示）
    "recognizer": {"mode": "regex", "label": "正则识别（回退）", "detail": ""},
    # TG pipeline diagnostics: where messages stop, at a glance.
    "tg_diag": {
        "folder_chats": 0,        # Crypto folder chats resolved
        "dialogs_total": 0,       # dialogs seen last prime (main+archived)
        "dialogs_archived": 0,    # of those, archived list
        "club_found": [],         # club chat names resolved
        "club_missing": [],       # club chat names not resolved
        "group_chats": 0,         # watched 交流群 (megagroup/基本群)
        "channel_chats": 0,       # watched 发单频道 (broadcast/个人)
        "group_rejected": 0,      # 交流群闲聊被严格规则过滤
        "received": 0,            # realtime msgs from watched chats
        "catchup_seen": 0,        # msgs scanned by manual catch-up
        "prefilter_pass": 0,      # passed signal prefilter
        "inserted": 0,            # newly inserted signals
        "live_attached": 0,       # 实盘动态已挂原开仓卡
        "live_orphan": 0,         # 实盘动态暂无原卡（待认领）
        "rejected": 0,            # rejected by prefilter
        "reject_reasons": {},     # reason -> count
        "last_msg_at": None,      # last watched-chat message time
        "last_msg_chat": "",      # ... and which chat
    },
}
_subscribers = set()

# 图表页当前币种（行情流额外订阅它，逐秒 tick 推前端更新当前 K 线）
chart_watch = {"coin": None, "source": "币安"}


def set_chart_watch(coin, source="币安"):
    chart_watch.update(coin=coin or None,
                       source=source if source in ("币安", "欧易", "Bitget")
                       else "币安")
    return dict(chart_watch)


def set_status(src, state, detail=""):
    status[src]["state"] = state
    status[src]["detail"] = detail


def mark_signal(src):
    status[src]["last_signal"] = time.time()


def diag(**fields):
    status["tg_diag"].update(fields)


def diag_inc(field, n=1):
    status["tg_diag"][field] = status["tg_diag"].get(field, 0) + n


def diag_reject(reason):
    d = status["tg_diag"]
    d["rejected"] = d.get("rejected", 0) + 1
    reasons = d.setdefault("reject_reasons", {})
    reasons[reason] = reasons.get(reason, 0) + 1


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
