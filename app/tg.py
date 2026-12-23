"""Telegram read-only listener + manual catch-up. NEVER sends anything.
Own independent session file in data/ (never copy another client's session).
Catch-up reuses the listener's single client in the same process/event loop,
so there is never a second connection on the same session."""
import asyncio, logging, os, time
from urllib.parse import urlparse
from . import config, db, llm, state
from .config import DATA
from .parser import (candidate_reason, live_position_event, parse,
                     parse_live_event)

log = logging.getLogger("signal-app.tg")

# 汇盈旧群 2158856702/3938375331 已迁移废弃（2026-12-18 实证：账号已被
# 移出、解析返回私有无权访问），新群为「币圈行情学习群」6087108316。
CLUB_IDS = {1376870783, 6087108316}
CLUB_NAMES = {1376870783: "极客俱乐部合约交流群",
              6087108316: "币圈行情学习群（汇盈新群）"}
SESSION = os.path.join(DATA, "tg_session")
_client = None
_pending = {}   # login flow state
_on_new = None
_on_update = None   # 实盘动态挂卡后通知看板刷新（不弹窗）
_chats = {}     # raw chat id -> display name (Crypto folder)
_entities = {}  # raw chat id -> Telethon entity (folder + clubs)
_kinds = {}     # raw chat id -> "group" 交流群 / "channel" 发单频道
_catchup_lock = asyncio.Lock()
_handler_registered = False
# AI 语义识别：异步处理不阻塞监听；并发限流 3；同消息去重不重复调用。
RECOGNIZE_TIMEOUT = 10        # 秒，超时按无效丢弃记日志
_recognize_sem = asyncio.Semaphore(10)  # 并发识别，防排队延迟
_seen = {}                    # sig id -> ts，已送识别/已入库（防重复调用）


def _claim(sig_id):
    """同步占位去重（在 create_task 前调用，防并发重复送识别）。"""
    if sig_id in _seen or db.get(sig_id):
        return False
    _seen[sig_id] = time.time()
    if len(_seen) > 5000:     # 只保留最近占位，旧消息靠 db 去重
        for k in list(_seen)[:2500]:
            del _seen[k]
    return True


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


def _filter_title(f):
    t = getattr(f, "title", "")
    return t if isinstance(t, str) else getattr(t, "text", "")


async def _resolve_peers(client, peers):
    """Resolve filter peers to entities, caching each. Returns {id: name}."""
    ids = {}
    for peer in peers or []:
        try:
            ent = await client.get_entity(peer)
        except Exception:
            continue
        if getattr(ent, "id", None) is None:
            continue
        _note_entity(ent)
        ids[ent.id] = _ent_name(ent, str(ent.id))
    return ids


async def _folder_chats(client):
    """Chats in the Crypto folder. Title match wins; folder id 2 is only a
    fallback (ids are per-account and another folder could hold id 2).
    Pinned peers are folder members too and must be included."""
    from telethon.tl.functions.messages import GetDialogFiltersRequest
    filters = (await client(GetDialogFiltersRequest())).filters
    chosen = None
    for f in filters:
        if hasattr(f, "include_peers") and \
                _filter_title(f).strip().lower() == "crypto":
            chosen = f
            break
    if chosen is None:
        for f in filters:
            if getattr(f, "id", None) == 2 and hasattr(f, "include_peers"):
                chosen = f
                break
    if chosen is None:
        state.diag(folder_chats=0)
        return {}
    peers = list(getattr(chosen, "include_peers", []) or []) + \
        list(getattr(chosen, "pinned_peers", []) or [])
    ids = await _resolve_peers(client, peers)
    state.diag(folder_chats=len(ids))
    _diag_kinds()
    return ids


async def _all_filter_peers(client):
    """Entities from every dialog folder's peers. Club chats may live in
    some other folder even when absent from the main dialog list."""
    from telethon.tl.functions.messages import GetDialogFiltersRequest
    names = {}
    try:
        filters = (await client(GetDialogFiltersRequest())).filters
    except Exception:
        return names
    for f in filters:
        peers = list(getattr(f, "include_peers", []) or []) + \
            list(getattr(f, "pinned_peers", []) or [])
        names.update(await _resolve_peers(client, peers))
    return names


def _raw_id(cid):
    """Marked chat_id -> bare entity id. Telethon marks channels as
    -100<id>, basic groups as -<id>, users as +<id>."""
    try:
        from telethon import utils
        return utils.resolve_id(cid)[0]
    except Exception:
        raw = abs(cid)
        if raw > 10 ** 12 and str(raw).startswith("100"):
            raw = int(str(raw)[3:])
        return raw


def _prepare(raw, name, text, msg_id, msg_date, pinned=False,
             source="tg", kind_override=None, diag_out=None):
    """同步段：宽松预筛 + 去重占位 + 组装信号。返回 (sig, cfg) 或 None。
    识别模式：AI 语义识别开且接口已配 -> semantic 宽松预筛后送大模型；
    否则回退正则预筛（含平仓播报过滤），模式写入状态供界面明示。"""
    cfg = config.load()
    state.status["recognizer"] = llm.recognizer_status(cfg)
    kind = kind_override or _kind_of(raw)
    # 实盘仓位变动（加仓/减仓/平仓/清仓）：不上新卡，挂到原开仓卡
    # 显示；找不到原卡先存孤儿，开仓卡后到时认领。不送大模型。
    live_ev = parse_live_event(text)
    if live_ev:
        sig_id = f"{source}:{raw}:{msg_id}"
        if not _claim(sig_id):
            if diag_out is not None:
                diag_out["result"] = "重复去重"
            return None
        ts = msg_date.timestamp() if msg_date else time.time()
        inserted, attached_id = db.insert_live_event(
            {"id": sig_id, "source_name": name, "raw_text": text,
             "event_time": ts, **live_ev})
        if not inserted:
            if diag_out is not None:
                diag_out["result"] = "实盘动态重复"
            return None
        if attached_id:
            state.diag_inc("live_attached")
            log.info("TG 实盘动态挂卡 [%s] %s %s -> %s", name,
                     live_ev["event"], live_ev["coin"], attached_id)
            return {"_live_update": attached_id, "id": sig_id}, cfg
        if diag_out is not None:
            diag_out["result"] = "实盘动态待认领"
        state.diag_inc("live_orphan")
        log.info("TG 实盘动态暂无原卡 [%s] %s %s（存孤儿待认领）",
                 name, live_ev["event"], live_ev["coin"])
        return None
    semantic = llm.semantic_active(cfg)
    ok, reason = candidate_reason(text, kind, pinned=pinned,
                                  semantic=semantic)
    if not ok:
        if reason != "平仓播报过滤":  # 平仓播报静默过滤，不计数
            state.diag_reject(reason)
            if kind == "group":
                state.diag_inc("group_rejected")
        if cfg.get("tg_debug_log"):
            log.info("TG 预筛拒绝 [%s] %s: %s", name, reason,
                     (text or "")[:160].replace("\n", " | "))
        if diag_out is not None:
            diag_out["result"] = f"预筛拒绝：{reason}"
        return None
    sig_id = f"{source}:{raw}:{msg_id}"
    if not _claim(sig_id):
        if diag_out is not None:
            diag_out["result"] = "重复去重"
        return None
    state.diag_inc("prefilter_pass")
    ts = msg_date.timestamp() if msg_date else time.time()
    if pinned:
        # A still-pinned group order is live even if posted days ago;
        # board lifecycle is 12h from signal_time, so date it from now.
        ts = max(ts, time.time())
    sig = {"id": sig_id, "source": source, "source_name": name,
           "raw_text": text, "signal_time": ts, "_kind": kind,
           **parse(text)}
    return sig, cfg


async def _finish(sig, cfg, diag_out=None):
    """异步段：语义识别（限流/超时）-> 入库 -> 通知。返回是否新入库。
    模型抽取字段优先，正则解析补模型没抽到的字段。识别判无效/解析
    失败/超时一律不上板；超时与接口错误释放占位，手动刷新可重试。"""
    if sig.get("_live_update"):
        # 实盘动态已挂原卡：只刷新看板，不弹窗、不重新分析
        if diag_out is not None:
            diag_out["result"] = "实盘动态已挂卡"
        if _on_update:
            await _on_update(sig["_live_update"])
        return False
    if llm.semantic_active(cfg):
        try:
            async with _recognize_sem:
                rec = await asyncio.wait_for(
                    llm.recognize(cfg, sig["raw_text"], sig["source_name"],
                                  sig.get("_kind", "channel"),
                                  timeout=RECOGNIZE_TIMEOUT),
                    timeout=RECOGNIZE_TIMEOUT + 5)
        except Exception as e:
            _seen.pop(sig["id"], None)
            log.warning("TG AI 识别失败丢弃 [%s] %s: %s",
                        sig["source_name"], sig["id"], str(e)[:200])
            if diag_out is not None:
                diag_out["result"] = f"AI识别失败：{str(e)[:80]}"
            return False
        if not rec.get("valid"):
            log.info("TG AI 判无效 [%s] %s: %s", sig["source_name"],
                     rec.get("reason", ""),
                     (sig["raw_text"] or "")[:120].replace("\n", " | "))
            if diag_out is not None:
                diag_out["result"] = f"AI判无效：{rec.get('reason') or '非有效新开单'}"
            return False
        for field in ("coin", "direction", "entry", "sl", "tp"):
            if rec.get(field):
                sig[field] = rec[field]
        if live_position_event(sig["raw_text"]) == "开仓":
            # 实盘开仓字段以确定性解析为准：模型可能误抽快照段的
            # 开仓均价/其他持仓，顶部事件段的成交均价才是入场
            det = parse(sig["raw_text"])
            for field in ("coin", "direction", "entry"):
                if det.get(field):
                    sig[field] = det[field]
    sig.pop("_kind", None)
    merged = db.apply_supplement(sig)
    if merged:
        if diag_out is not None:
            diag_out["result"] = "补充合并原卡"
        log.info("TG 后续补充修正估算卡 [%s] -> %s", sig["source_name"], merged)
        if _on_update:
            await _on_update(merged)
        return False
    if db.insert(sig):
        claimed = db.attach_orphan_events(sig)
        if claimed:
            state.diag_inc("live_attached", claimed)
            log.info("TG 开仓卡认领孤儿动态 %s 条 -> %s", claimed, sig["id"])
        if diag_out is not None:
            age_h = (time.time() - sig["signal_time"]) / 3600
            diag_out["result"] = (
                "已入库上板" if age_h <= 12 else
                f"已入库但消息已超12小时（{age_h:.1f}小时前），不上板")
        state.diag_inc("inserted")
        _lat = time.time() - sig["signal_time"]
        if 0 <= _lat < 3600:
            state.diag(last_latency_s=round(_lat, 1),
                       last_latency_src=sig["source_name"])
            if _lat > 30:
                log.warning("信号延迟 %.0f 秒 [%s] %s", _lat,
                            sig["source_name"], sig.get("coin"))
        state.mark_signal(sig.get("source") if sig.get("source") in state.status else "tg")
        if _on_new:
            await _on_new(sig["id"])
        return True
    if db.rescue_stale(sig):
        if diag_out is not None:
            diag_out["result"] = "已修正消息时间并上板"
        if _on_new:
            await _on_new(sig["id"])
        return True
    if diag_out is not None:
        diag_out["result"] = "重复入库去重"
    return False


async def _ingest(raw, name, text, msg_id, msg_date, pinned=False):
    """Shared prefilter/recognize/insert for realtime + catch-up.
    Returns True when a new signal was inserted."""
    prepared = _prepare(raw, name, text, msg_id, msg_date, pinned)
    if not prepared:
        return False
    return await _finish(*prepared)


def _ent_name(ent, fallback=None):
    return (getattr(ent, "title", None)
            or getattr(ent, "first_name", None) or fallback)


def _chat_kind(ent):
    """交流群 vs 发单频道按实体类型自动区分（不硬编码名单）：
    megagroup/基本群=交流群（严格预筛），broadcast/个人用户=发单频道
    （放宽预筛）。未知类型返回 None，由调用方兜底。"""
    if ent is None:
        return None
    if getattr(ent, "megagroup", None):
        return "group"
    if getattr(ent, "broadcast", None):
        return "channel"
    tname = type(ent).__name__
    if tname == "Chat":
        return "group"
    if tname in ("User", "Channel"):
        return "channel"
    return None


def _note_entity(ent):
    if ent is None or getattr(ent, "id", None) is None:
        return
    _entities[ent.id] = ent
    kind = _chat_kind(ent)
    if kind:
        _kinds[ent.id] = kind


def _kind_of(raw):
    return _kinds.get(raw) or ("group" if raw in CLUB_IDS else "channel")


def _diag_kinds():
    watched = set(_chats) | CLUB_IDS
    state.diag(
        group_chats=sum(1 for c in watched if _kind_of(c) == "group"),
        channel_chats=sum(1 for c in watched if _kind_of(c) == "channel"))


async def _prime_entities(client):
    """Load dialog entities (with access_hash) into the cache.

    Club chats are not in the Crypto folder, so _folder_chats() never
    caches them; resolving a bare PeerChannel(id) then fails because
    Telethon needs the channel's access_hash, which only comes with a
    real entity. Sources, in order: every folder's peers, the main
    dialog list, and the archived dialog list (archived chats are NOT
    in the default list). Returns {raw_id: name} for everything seen."""
    names = {}
    names.update(await _all_filter_peers(client))
    total = archived_n = 0
    for archived in (False, True):
        try:
            if hasattr(client, "iter_dialogs"):
                dialogs = [d async for d in
                           client.iter_dialogs(limit=None, archived=archived)]
            elif hasattr(client, "get_dialogs"):
                dialogs = await client.get_dialogs(limit=None)
            else:
                dialogs = []
        except Exception as e:
            log.warning("TG 加载对话列表(archived=%s)失败: %s", archived, e)
            continue
        for d in dialogs:
            ent = getattr(d, "entity", None)
            if ent is None or getattr(ent, "id", None) is None:
                continue
            _note_entity(ent)
            names[ent.id] = getattr(d, "name", None) or _ent_name(ent, str(ent.id))
            total += 1
            if archived:
                archived_n += 1
    state.diag(dialogs_total=total, dialogs_archived=archived_n,
               club_found=[CLUB_NAMES[c] for c in sorted(CLUB_IDS)
                           if c in _entities],
               club_missing=[CLUB_NAMES[c] for c in sorted(CLUB_IDS)
                             if c not in _entities])
    _diag_kinds()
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
        if any(cid not in _entities for cid in CLUB_IDS):
            try:
                dialog_names = await _prime_entities(_client)
            except Exception as e:
                log.warning("TG 加载对话列表失败: %s", e)
        cutoff = time.time() - 12 * 3600
        new = 0
        pending = []    # 语义识别任务（并发限流在 _finish 内信号量控制）
        failures = []   # "名字(id)：原因"
        missing = []    # club chats absent from the dialog list
        for raw, name in targets.items():
            label = name or dialog_names.get(raw) or CLUB_NAMES.get(raw) or str(raw)
            try:
                ent = _entities.get(raw)
                if ent is None:
                    if raw in CLUB_IDS and dialog_names:
                        missing.append(f"{label}({raw})")
                        log.warning("TG 补抓：对话列表中未找到俱乐部群 %s(%s)",
                                    label, raw)
                        continue
                    from telethon.tl.types import PeerChannel
                    ent = await _client.get_entity(PeerChannel(raw))
                    _note_entity(ent)
                name = _ent_name(ent, label)
                async for msg in _client.iter_messages(ent, limit=limit_per_chat):
                    if msg.date and msg.date.timestamp() < cutoff:
                        break
                    state.diag_inc("catchup_seen")
                    prepared = _prepare(raw, name, msg.text or "",
                                        msg.id, msg.date)
                    if prepared:
                        pending.append(asyncio.create_task(_finish(*prepared)))
                if _kind_of(raw) == "group":
                    # Group official orders often sit in the pinned
                    # message, not in recent history. Same strict rule.
                    try:
                        from telethon.tl.types import InputMessagesFilterPinned
                        async for msg in _client.iter_messages(
                                ent, limit=1,
                                filter=InputMessagesFilterPinned()):
                            state.diag_inc("catchup_seen")
                            prepared = _prepare(raw, name, msg.text or "",
                                                msg.id, msg.date,
                                                pinned=True)
                            if prepared:
                                pending.append(asyncio.create_task(
                                    _finish(*prepared)))
                    except Exception as e:
                        log.warning("TG 补抓置顶 %s(%s) 失败: %s", label, raw, e)
                await _mark_read(raw, ent)
            except Exception as e:
                failures.append(f"{label}({raw})：{_short_reason(e)}")
                log.warning("TG 补抓会话 %s(%s) 失败: %s", label, raw, e)
        if pending:
            # 等本轮识别全部完成再报新增数（并发上限 3，单条超时丢弃）
            results = await asyncio.gather(*pending, return_exceptions=True)
            new = sum(1 for r in results if r is True)
        _diag_kinds()
        notes = []
        if failures:
            notes.append(f"{len(failures)} 个会话补抓失败："
                         + "；".join(failures))
        if missing:
            d = state.status["tg_diag"]
            notes.append(
                "仍未找到俱乐部群 " + "、".join(missing)
                + f"（已查对话列表 {d.get('dialogs_total', 0)} 个"
                + f"，含归档 {d.get('dialogs_archived', 0)} 个"
                + "，及全部文件夹；请确认该账号仍在群内、群未迁移"
                + "；实时监听不受影响）")
            state.set_status(
                "tg", "已连接",
                f"监听 Crypto 文件夹 {len(_chats)} 个会话；"
                "未找到俱乐部群 " + "、".join(missing))
        return new, "；".join(notes)


async def shutdown():
    if _client is not None and _client.is_connected():
        try:
            await _client.disconnect()
        except Exception:
            pass



_last_read_ack = {}


async def _mark_read(raw, ent=None):
    """把已扫描频道设为已读（设置 tg_mark_read 可关，60 秒内同频道只发一次）。"""
    if not config.load().get("tg_mark_read", True):
        return
    now = time.time()
    if now - _last_read_ack.get(raw, 0) < 60:
        return
    _last_read_ack[raw] = now
    try:
        await _client.send_read_acknowledge(ent or _entities.get(raw))
    except Exception as e:
        log.warning("TG 设已读失败 %s: %s", raw, e)


async def _handle_event(event):
    """Realtime NewMessage handler (module-level so tests can drive it)."""
    try:
        if state.is_paused():
            return
        raw = _raw_id(event.chat_id)
        if raw not in CLUB_IDS and raw not in _chats:
            return
        name = _chats.get(raw) or CLUB_NAMES.get(raw)
        if not name or raw not in _kinds:
            chat = await event.get_chat()
            _note_entity(chat)
            name = name or getattr(chat, "title", None) or str(raw)
        state.diag_inc("received")
        state.diag(last_msg_at=time.time(), last_msg_chat=name)
        prepared = _prepare(raw, name, event.message.text or "",
                            event.message.id, event.message.date)
        if prepared:
            # 识别异步跑，不阻塞监听；卡片/弹窗在识别通过后出现
            asyncio.create_task(_finish(*prepared))
        asyncio.create_task(_mark_read(raw))
    except Exception as e:
        state.set_status("tg", "处理出错", str(e)[:200])


async def run(on_new, on_update=None):
    global _client, _on_new, _on_update, _handler_registered
    _on_new = on_new
    _on_update = on_update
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
                             f"监听 Crypto 文件夹 {len(_chats)} 个会话 + 2 个俱乐部群")

            async def refresh():
                while True:
                    await asyncio.sleep(3600)
                    try:
                        _chats.update(await _folder_chats(_client))
                    except Exception:
                        pass
            task = asyncio.create_task(refresh())

            if not _handler_registered:
                _client.add_event_handler(_handle_event,
                                          events.NewMessage)
                _handler_registered = True

            await _client.run_until_disconnected()
            task.cancel()
            if not state.is_paused():
                state.set_status("tg", "已断开", "自动重连中")
        except Exception as e:
            state.set_status("tg", "连接失败", str(e)[:200])
        await asyncio.sleep(10)


async def ingest_web(name, text, key, ts=None):
    """SafeXTM 网页监控接入：与 TG 同流水线（预筛/AI识别/入库/通知）。
    发单群按 channel 放宽预筛；key 为脚本给的消息指纹，重复发送去重。"""
    from datetime import datetime, timezone
    # 下午误解析纠正：旧脚本把「下午1:30」算成凌晨，送来时间正好
    # 比现在早约 12 小时且本地小时 <12 -> 按下午 +12 小时
    if ts and 11 * 3600 < time.time() - ts < 13 * 3600:
        if datetime.fromtimestamp(ts).hour < 12:
            ts += 12 * 3600
    msg_date = datetime.fromtimestamp(ts, tz=timezone.utc) if ts else None
    diag = {}
    # 旧时间卡救援优先于一切去重：同 id 带更新消息时间重送 -> 修正回板
    if ts and db.rescue_stale({"id": f"safextm:{name}:{key}",
                               "signal_time": ts}):
        diag["result"] = "已修正消息时间并上板"
        st = state.status["webmon"]
        recent = st.setdefault("recent", [])
        recent.append({"time": time.time(), "chat": name,
                       "text": (text or "")[:80].replace("\n", " "),
                       "result": diag["result"]})
        del recent[:-20]
        st["last_result"] = diag["result"]
        if _on_new:
            await _on_new(f"safextm:{name}:{key}")
        return f"safextm:{name}:{key}"
    if db.recent_duplicate("safextm", name, text):
        diag["result"] = "重复去重（同文10分钟内）"
        prepared = None
        sid = None
        result = diag["result"]
        st = state.status["webmon"]
        recent = st.setdefault("recent", [])
        recent.append({"time": time.time(), "chat": name,
                       "text": (text or "")[:80].replace("\n", " "),
                       "result": result})
        del recent[:-20]
        st["last_result"] = result
        return None
    prepared = _prepare(name, name, text, key, msg_date,
                        source="safextm", kind_override="channel",
                        diag_out=diag)
    sid = None
    if prepared:
        sig = prepared[0]
        inserted = await _finish(*prepared, diag_out=diag)
        sid = sig["id"] if inserted else None
    result = diag.get("result") or ("已入库上板" if sid else "未入库")
    if "去重" in result:
        # 诊断：把送来的消息时间与库中卡时间都打出来，定位救援为何没触发
        from datetime import datetime as _dt
        exist = db.get(f"safextm:{name}:{key}")
        fmt = lambda t: _dt.fromtimestamp(t).strftime("%m-%d %H:%M") if t else "无"
        result += (f"（送来时间 {fmt(ts)}，库中卡 "
                   f"{fmt(exist['signal_time']) if exist else '不存在'}"
                   f"{'，已移除' if exist and exist.get('dismissed') else ''}）")
    st = state.status["webmon"]
    recent = st.setdefault("recent", [])
    recent.append({"time": time.time(), "chat": name,
                   "text": (text or "")[:80].replace("\n", " "),
                   "result": result})
    del recent[:-20]
    st["last_result"] = result
    log.info("SafeXTM 消息处理 [%s] %s: %s", name, result,
             (text or "")[:100].replace("\n", " | "))
    return sid
