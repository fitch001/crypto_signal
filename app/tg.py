"""Telegram read-only listener + manual catch-up. NEVER sends anything.
Own independent session file in data/ (never copy another client's session).
Catch-up reuses the listener's single client in the same process/event loop,
so there is never a second connection on the same session."""
import asyncio, logging, os, time
from urllib.parse import urlparse
from . import config, db, state
from .config import DATA
from .parser import is_signal_candidate, parse

log = logging.getLogger("signal-app.tg")

CLUB_IDS = {1376870783, 2158856702, 3938375331}
SESSION = os.path.join(DATA, "tg_session")
_client = None
_pending = {}   # login flow state
_on_new = None
_chats = {}     # raw chat id -> display name (Crypto folder)
_entities = {}  # raw chat id -> Telethon entity (folder + clubs)
_catchup_lock = asyncio.Lock()


def _proxy_tuple(proxy):
    if not proxy:
        return None
    p = urlparse(proxy if "://" in proxy else "http://" + proxy)
    kind = "socks5" if p.scheme.startswith("socks") else "http"
    return (kind, p.hostname, p.port, True, p.username, p.password)


def make_client(cfg):
    from telethon import TelegramClient
    return TelegramClient(SESSION, int(cfg["tg_api_id"]), cfg["tg_api_hash"],
                          proxy=_proxy_tuple(cfg.get("proxy", "")))


async def send_code(cfg):
    global _client
    if not (cfg.get("tg_api_id") and cfg.get("tg_api_hash") and cfg.get("tg_phone")):
        raise ValueError("请先填 api_id、api_hash、手机号")
    if _client is None:
        _client = make_client(cfg)
    if not _client.is_connected():
        await _client.connect()
    if await _client.is_user_authorized():
        state.set_status("tg", "已连接")
        return {"already": True}
    sent = await _client.send_code_request(cfg["tg_phone"])
    _pending["phone_code_hash"] = sent.phone_code_hash
    return {"sent": True}


async def sign_in(cfg, code, password=""):
    from telethon.errors import SessionPasswordNeededError
    global _client
    if _client is None:
        _client = make_client(cfg)
    if not _client.is_connected():
        await _client.connect()
    try:
        await _client.sign_in(cfg["tg_phone"], code,
                              phone_code_hash=_pending.get("phone_code_hash"))
    except SessionPasswordNeededError:
        if not password:
            return {"need_password": True}
        await _client.sign_in(password=password)
    state.set_status("tg", "已连接")
    return {"ok": True}


async def _folder_chats(client):
    from telethon.tl.functions.messages import GetDialogFiltersRequest
    ids = {}
    filters = await client(GetDialogFiltersRequest())
    for f in filters.filters:
        title = getattr(f, "title", "")
        title = title if isinstance(title, str) else getattr(title, "text", "")
        if getattr(f, "id", None) == 2 or title.strip().lower() == "crypto":
            for peer in f.include_peers:
                try:
                    ent = await client.get_entity(peer)
                    ids[ent.id] = (getattr(ent, "title", None)
                                   or getattr(ent, "first_name", "") or str(ent.id))
                    _entities[ent.id] = ent
                except Exception:
                    pass
    return ids


def _raw_id(cid):
    raw = abs(cid)
    if raw > 10 ** 12 and str(raw).startswith("100"):
        raw = int(str(raw)[3:])
    return raw


async def _ingest(raw, name, text, msg_id, msg_date):
    """Shared prefilter/parse/insert for realtime + catch-up.
    Returns True when a new signal was inserted."""
    is_club = raw in CLUB_IDS
    if not is_signal_candidate(text, is_club):
        return False
    sig = {"id": f"tg:{raw}:{msg_id}", "source": "tg",
           "source_name": name, "raw_text": text,
           "signal_time": msg_date.timestamp() if msg_date else time.time(),
           **parse(text)}
    if db.insert(sig):
        state.mark_signal("tg")
        if _on_new:
            await _on_new(sig["id"])
        return True
    return False


async def catch_up(limit_per_chat=20):
    """Manual refresh: pull recent history from folder + club chats and run
    it through the same pipeline (dedupe by message id), catching anything
    the realtime listener missed. Returns (new_count, error_str)."""
    if state.is_paused():
        return 0, "监控已暂停"
    if _client is None or not _client.is_connected():
        return 0, "TG 未连接"
    try:
        if not await _client.is_user_authorized():
            return 0, "TG 未登录"
    except Exception as e:
        return 0, str(e)[:200]
    if _catchup_lock.locked():
        return 0, ""
    async with _catchup_lock:
        # refresh folder membership first so new chats are included
        try:
            _chats.update(await _folder_chats(_client))
        except Exception:
            pass
        targets = dict(_chats)
        for cid in CLUB_IDS:
            targets.setdefault(cid, None)
        cutoff = time.time() - 12 * 3600
        new = 0
        errors = 0
        for raw, name in targets.items():
            try:
                ent = _entities.get(raw)
                if ent is None:
                    from telethon.tl.types import PeerChannel
                    ent = await _client.get_entity(PeerChannel(raw))
                    _entities[raw] = ent
                if not name:
                    name = getattr(ent, "title", None) or str(raw)
                async for msg in _client.iter_messages(ent, limit=limit_per_chat):
                    if msg.date and msg.date.timestamp() < cutoff:
                        break
                    if await _ingest(raw, name, msg.text or "", msg.id, msg.date):
                        new += 1
            except Exception as e:
                errors += 1
                log.warning("TG 补抓会话 %s 失败: %s", raw, e)
        err = f"{errors} 个会话补抓失败" if errors and not new else ""
        return new, err


async def shutdown():
    if _client is not None and _client.is_connected():
        try:
            await _client.disconnect()
        except Exception:
            pass


async def run(on_new):
    global _client, _on_new
    _on_new = on_new
    from telethon import events
    while True:
        cfg = config.load()
        if state.is_paused():
            state.set_status("tg", "已暂停", "托盘菜单恢复监控后继续")
            await asyncio.sleep(5)
            continue
        if not (cfg.get("tg_api_id") and cfg.get("tg_api_hash")):
            state.set_status("tg", "未登录", "请在设置页填 api_id/api_hash 并登录")
            await asyncio.sleep(15)
            continue
        try:
            if _client is None:
                _client = make_client(cfg)
            if not _client.is_connected():
                await _client.connect()
            if not await _client.is_user_authorized():
                state.set_status("tg", "未登录", "请在设置页完成验证码登录")
                await asyncio.sleep(15)
                continue
            _chats.update(await _folder_chats(_client))
            state.set_status("tg", "已连接",
                             f"监听 Crypto 文件夹 {len(_chats)} 个会话 + 3 个俱乐部群")

            async def refresh():
                while True:
                    await asyncio.sleep(3600)
                    try:
                        _chats.update(await _folder_chats(_client))
                    except Exception:
                        pass
            task = asyncio.create_task(refresh())

            @_client.on(events.NewMessage)
            async def handler(event):
                try:
                    if state.is_paused():
                        return
                    raw = _raw_id(event.chat_id)
                    if raw not in CLUB_IDS and raw not in _chats:
                        return
                    name = _chats.get(raw)
                    if not name:
                        chat = await event.get_chat()
                        name = getattr(chat, "title", None) or str(raw)
                    await _ingest(raw, name, event.message.text or "",
                                  event.message.id, event.message.date)
                except Exception as e:
                    state.set_status("tg", "处理出错", str(e)[:200])

            await _client.run_until_disconnected()
            task.cancel()
            _client.remove_event_handler(handler)
            if not state.is_paused():
                state.set_status("tg", "已断开", "自动重连中")
        except Exception as e:
            state.set_status("tg", "连接失败", str(e)[:200])
        await asyncio.sleep(10)
