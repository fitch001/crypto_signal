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
CLUB_NAMES = {1376870783: "极客俱乐部合约交流群",
              2158856702: "汇盈俱乐部行情学习群",
              3938375331: "汇盈俱乐部（行情交流群）"}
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


def _ent_name(ent, fallback=None):
    return (getattr(ent, "title", None)
            or getattr(ent, "first_name", None) or fallback)


async def _prime_entities(client):
    """Load every dialog's entity into the cache.

    Club chats are not in the Crypto folder, so _folder_chats() never
    caches them; resolving a bare PeerChannel(id) then fails because
    Telethon needs the channel's access_hash, which only comes with a
    real entity. The dialog list carries full entities (access_hash
    included), so prime the cache from there before catch-up.
    Returns {raw_id: name} for all dialogs seen."""
    names = {}
    dialogs = []
    if hasattr(client, "iter_dialogs"):
        async for d in client.iter_dialogs():
            dialogs.append(d)
    elif hasattr(client, "get_dialogs"):
        dialogs = await client.get_dialogs()
    for d in dialogs:
        ent = getattr(d, "entity", None)
        if ent is None or getattr(ent, "id", None) is None:
            continue
        _entities[ent.id] = ent
        names[ent.id] = getattr(d, "name", None) or _ent_name(ent, str(ent.id))
    return names


def _short_reason(e):
    msg = str(e).strip() or e.__class__.__name__
    return msg[:100]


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
            targets.setdefault(cid, CLUB_NAMES.get(cid))
        # Club chats aren't in the folder cache: prime entity cache from
        # the dialog list (carries access_hash) before resolving targets.
        dialog_names = {}
        if any(raw not in _entities for raw in targets):
            try:
                dialog_names = await _prime_entities(_client)
            except Exception as e:
                log.warning("TG 加载对话列表失败: %s", e)
        cutoff = time.time() - 12 * 3600
        new = 0
        failures = []   # "名字(id)：原因"
        missing = []    # club chats absent from the dialog list
        for raw, name in targets.items():
            label = name or dialog_names.get(raw) or CLUB_NAMES.get(raw) or str(raw)
            try:
                ent = _entities.get(raw)
                if ent is None:
                    if raw in CLUB_IDS and dialog_names:
                        # Dialogs loaded fine but this club isn't in them:
                        # user likely left / never joined. Say so plainly
                        # instead of a mysterious failure.
                        missing.append(f"{label}({raw})")
                        log.warning("TG 补抓：对话列表中未找到俱乐部群 %s(%s)，"
                                    "可能未加入", label, raw)
                        continue
                    from telethon.tl.types import PeerChannel
                    ent = await _client.get_entity(PeerChannel(raw))
                    _entities[raw] = ent
                name = _ent_name(ent, label)
                async for msg in _client.iter_messages(ent, limit=limit_per_chat):
                    if msg.date and msg.date.timestamp() < cutoff:
                        break
                    if await _ingest(raw, name, msg.text or "", msg.id, msg.date):
                        new += 1
            except Exception as e:
                failures.append(f"{label}({raw})：{_short_reason(e)}")
                log.warning("TG 补抓会话 %s(%s) 失败: %s", label, raw, e)
        notes = []
        if failures:
            notes.append(f"{len(failures)} 个会话补抓失败："
                         + "；".join(failures))
        if missing:
            notes.append("未在对话列表中找到 " + "、".join(missing)
                         + "，可能未加入该群（实时监听不受影响）")
            state.set_status(
                "tg", "已连接",
                f"监听 Crypto 文件夹 {len(_chats)} 个会话；"
                "未找到俱乐部群 " + "、".join(missing) + "，可能未加入")
        return new, "；".join(notes)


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
