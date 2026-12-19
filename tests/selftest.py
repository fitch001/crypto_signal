"""Self-test with mock data. Run: python tests/selftest.py"""
import asyncio, json, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import binance, chart, config, db, feed, indicators, kol, llm, logclean, notify, state, tg, tray
from app.parser import (candidate_reason, is_signal_candidate, parse,
                        parse_live_event)

# 1) parser
t = "BTC 做多 入场 45000-45500 止损 44000 止盈 47500 49000"
assert is_signal_candidate(t, "channel")
p = parse(t)
assert p == {"coin": "BTC", "direction": "long", "entry": [45000, 45500],
             "sl": 44000, "tp": [47500, 49000]}, p
assert not is_signal_candidate("今天行情不错", "channel")
# 交流群严格规则：结构单（入场+止损标签齐全）通过，闲聊/晒单/口头喊单拒
assert is_signal_candidate(t, "group")
assert is_signal_candidate("体验单 ETH 做空 挂单 1500 止损 1550", "group")
assert is_signal_candidate("策略单 BTC 做多 45000", "group")
assert is_signal_candidate("布局单 ETH 限价单 1500 做空", "group")
for chat in ("BTC 要涨了冲", "我刚多了一单 BTC 45000 赚麻了",
             "ETH 1500 附近想空一下",
             "兄弟们 45000 做多冲冲冲"):
    assert not is_signal_candidate(chat, "group"), chat
    ok_g, reason_g = candidate_reason(chat, "group")
    assert "交流群闲聊过滤" in reason_g, reason_g
# 平仓播报负向过滤：频道/交流群/置顶同规则，带币种方向价格也不上板
for bc in ("BTC 多单已止盈离场，落袋 30%",
           "ETH 平仓了，恭喜跟上的朋友，1500 空单完美止盈",
           "昨日策略复盘：BTC 45000 多单成功止盈，战绩再创新高",
           "BTC 已平仓 46200，獲利了結了，恭喜跟單",
           "ETH 空单止损出局 1550，小亏离场",
           "BTC 多单已减仓一半 46000，剩余仓位继续持有",
           "體驗單 BTC 已止盈離場 47500 落袋為安"):
    for kind in ("channel", "group"):
        ok_b, reason_b = candidate_reason(bc, kind)
        assert not ok_b and reason_b == "平仓播报过滤", (bc, kind, reason_b)
    assert not is_signal_candidate(bc, "channel", pinned=True), bc
# 先平后开复合消息例外放行（官方单标记 / 入场标签+新点位 / 新单标记）
assert is_signal_candidate(
    "BTC 多单已止盈离场落袋。体验单 ETH 做空 挂单 1500 止损 1550", "group")
assert is_signal_candidate(
    "ETH 已平仓。接下来 BTC 做多，入场 45000 止损 44000 止盈 47500", "channel")
assert is_signal_candidate(
    "上单完美止盈，新单来了：SOL 做多 180 止损 175", "channel")
# 实盘持仓监控：只有开仓是新市价单（入场=顶部成交均价），加仓/减仓/
# 平仓/快照一律过滤（语义/正则两模式、频道/交流群同规则），快照段的
# 开仓均价与其它持仓绝不解析。样本为 2026-12-18 发烧好了呢实盘加仓原文节选
live_add = ("【币安｜实盘】发烧好了呢\n\n📈加仓\n币种：ANTUSDT\n方向：做空🟥\n"
            "加仓数量：100.000 ANT\n成交均价：141.104017 USDT\n"
            "仓位变化：1,277.770 → 1,377.770 ANT\n成交时间：12月18日 23:10:52\n\n"
            "当前全部持仓\n持仓数量：6\n\n币种：ANTUSDT｜10x 全仓\n方向：做空🟥\n"
            "持仓数量：1,377.770 ANT\n开仓均价：138.11943198 USDT\n标记价格：141.83 USDT\n"
            "浮动盈亏：-5,112.30930091 USDT\n\n币种：BTCUSDT｜75x 全仓\n方向：做空🟥\n"
            "开仓均价：45,221.94041405 USDT")
for kind in ("channel", "group"):
    for sem in (False, True):
        ok_l, reason_l = candidate_reason(live_add, kind, semantic=sem)
        assert not ok_l and "实盘加仓过滤" in reason_l, (kind, sem, reason_l)
live_open = live_add.replace("📈加仓", "📈开仓").replace(
    "加仓数量：100.000 ANT", "开仓数量：1,377.770 ANT").replace(
    "仓位变化：1,277.770 → 1,377.770 ANT", "仓位变化：0 → 1,377.770 ANT")
for kind in ("channel", "group"):
    for sem in (False, True):
        assert candidate_reason(live_open, kind, semantic=sem)[0], (kind, sem)
pl = parse(live_open)
assert pl["coin"] == "ANT" and pl["direction"] == "short" \
    and pl["entry"] == [141.104017], pl   # 成交均价，不是快照开仓均价 138.119
for ev in ("减仓", "平仓", "清仓"):
    msg = live_add.replace("📈加仓", f"📉{ev}")
    assert not candidate_reason(msg, "channel", semantic=True)[0], ev
    assert not candidate_reason(msg, "channel")[0], ev
# 无事件行的纯持仓快照播报同样不上板
live_snap = "【币安｜实盘】某人\n\n当前全部持仓\n币种：BTCUSDT｜10x 全仓\n方向：做多🟩\n开仓均价：45000 USDT"
assert not candidate_reason(live_snap, "channel", semantic=True)[0]
# 普通带单的加仓建议（无实盘监控结构）不受影响，照常上板
assert is_signal_candidate("BTC 46000附近加仓做多 止损45500 止盈47500", "channel")
# 裸点位标签不是播报：止盈/獲利了結價标签照常通过（繁体样本见下）
assert is_signal_candidate("BTC 做多 入场45000 止损44000 止盈47500", "channel")
# 同一句口语单：频道放宽通过，交流群拒
assert is_signal_candidate("hype想空 66.66试试 轻仓带止损 止损就给67.3", "channel")
assert not is_signal_candidate("hype想空 66.66试试 轻仓带止损 止损就给67.3", "group")
# 置顶同规则，不放宽
assert not is_signal_candidate("BTC 要涨了冲", "group", pinned=True)
assert is_signal_candidate("体验单 BTC 做多 限价 45000 止损 44000",
                           "group", pinned=True)
# traditional-Chinese + informal real-world formats (from old board samples)
trad = "🎄 幣種：#UNI/USDT 買入：多頭限價單 槓桿：17倍 進場價：3.977美元 獲利了結價：4.234$ 停損價：3.695$"
assert is_signal_candidate(trad, "channel"), trad
pt = parse(trad)
assert pt["coin"] == "UNI" and pt["direction"] == "long" and pt["entry"] == [3.977] \
    and pt["sl"] == 3.695 and pt["tp"] == [4.234], pt
assert is_signal_candidate("41-42去多CRCL圆环互联", "channel")
assert parse("41-42去多CRCL圆环互联")["coin"] == "CRCL"
assert is_signal_candidate("hype想空 66.66试试 轻仓带止损 止损就给67.3", "channel")
assert parse("hype想空 66.66试试 轻仓带止损 止损就给67.3")["coin"] == "HYPE"
assert is_signal_candidate("NEAR 2.3570-2.42附近空 止损；2.45附近 止盈；2.26-2.15附近", "channel")
assert is_signal_candidate("GENIUS/USDT 進場;市价轻仓-0.2587附近多", "channel")
# Seven 社区市价体验单：无数字、繁体進空/進多，两种识别模式都要过
for _t, _d in [("#RIVER   市價進空  (體驗單）", "short"),
               ("#BTC  市價進空  （夜間體驗單）", "short"),
               ("#ETH 市價進多（體驗單）", "long")]:
    assert candidate_reason(_t, "channel", semantic=True)[0], _t
    assert candidate_reason(_t, "channel", semantic=False)[0], _t
    assert parse(_t)["direction"] == _d, _t
assert not is_signal_candidate("兄弟们今天大盘震荡 45000 46000 来回", "channel")
ok_r, reason = candidate_reason("闲聊", "channel")
assert not ok_r and reason
print("parser ok")

# 2) binance mapping + evaluate
assert binance.symbol_for("1000PEPE") == ("1000PEPEUSDT", 1)
assert binance.symbol_for("PEPE") == ("1000PEPEUSDT", 1000)
assert binance.symbol_for("XAU") == ("XAUUSDT", 1)  # TradFi perp, checked for real
assert binance.symbol_for("NVDA") == ("NVDAUSDT", 1)
assert binance.candidates("XAU")["欧易"] == [("XAU-USDT-SWAP", 1)]
# v4.17 入场状态机: 未入场->已入场->已止盈/已止损, 只前进不回退
sig = {"direction": "long", "entry": [45000], "sl": 44000, "tp": [47500]}
dist, verify, estate, eat = binance.evaluate(sig, 46000, now=1000)
assert estate == "未入场" and eat == 1000 and abs(dist - 2.222) < 0.01
sig.update(entry_state=estate, entry_state_at=eat)
_, _, estate, eat = binance.evaluate(sig, 44900, now=2000)
assert estate == "已入场" and eat == 2000
sig.update(entry_state=estate, entry_state_at=eat)
# 价格回到入场上方: 不回退
_, _, estate, eat = binance.evaluate(sig, 46000, now=3000)
assert estate == "已入场" and eat == 2000
_, _, estate, eat = binance.evaluate(sig, 43900, now=4000)
assert estate == "已止损" and eat == 4000
sig.update(entry_state=estate, entry_state_at=eat)
# 终态后涨到止盈也不改 (先到者胜)
_, _, estate, eat = binance.evaluate(sig, 47600, now=5000)
assert estate == "已止损" and eat == 4000
# 无价: 已有状态不回退; 从未判定=状态未知
_, verify, estate, _ = binance.evaluate(sig, None)
assert verify == "无核验" and estate == "已止损"
_, verify, estate, eat = binance.evaluate({"direction": "long"}, None)
assert verify == "无核验" and estate == "状态未知" and eat is None
# 市价单默认已入场; 区间单触边缘入场; 做空镜像
assert binance.evaluate({"direction": "long", "entry": []}, 100)[2] == "已入场"
assert binance.evaluate({"direction": "long", "entry": [90, 95]},
                        95)[2] == "已入场"
assert binance.evaluate({"direction": "long", "entry": [90, 95]},
                        96)[2] == "未入场"
assert binance.evaluate({"direction": "short", "entry": [105, 110],
                         "sl": 115, "tp": [90, 95]}, 104)[2] == "未入场"
assert binance.evaluate({"direction": "short", "entry": [105, 110],
                         "sl": 115, "tp": [90, 95]}, 105)[2] == "已入场"
assert binance.evaluate({"direction": "short", "entry": [105],
                         "sl": 115, "tp": [90, 95]}, 95)[2] == "已止盈"
assert binance.evaluate({"direction": "short", "entry": [105],
                         "sl": 115, "tp": [90]}, 116)[2] == "已止损"
print("binance evaluate ok")

# 3) kol item mapping
ks = kol.to_signal({"id": "x1", "kol_name": "测试KOL", "coin": "eth",
                    "direction": "short", "entry_price": [1500],
                    "stop_loss": "1550.0", "take_profit": [1400],
                    "published_at": "2026-12-18T00:00:00+00:00"})
assert ks["coin"] == "ETH" and ks["sl"] == 1550 and ks["id"] == "kol:x1"
print("kol mapping ok")

# 4) mock OpenAI-compatible server
RECOGNIZE_CALLS = {"n": 0}
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def do_GET(self):
        body = json.dumps({"data": [{"id": "mock-model-1"}]}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.end_headers(); self.wfile.write(body)
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        req = json.loads(self.rfile.read(n) or b"{}")
        if req.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for piece in ["止损放", "在关键位", "外侧。"]:
                chunk = {"choices": [{"delta": {"content": piece}}]}
                self.wfile.write(("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")
            return
        sys_prompt = (req.get("messages") or [{}])[0].get("content", "")
        if "识别员" in sys_prompt:      # AI 语义识别请求
            RECOGNIZE_CALLS["n"] += 1
            user_text = req["messages"][-1]["content"]
            if "慢响应" in user_text:
                time.sleep(2)
            if "坏JSON" in user_text:
                content = "这不是JSON"
            elif any(k in user_text for k in
                     ("已止盈离场", "平仓了", "战绩", "返佣", "行情分析")):
                content = json.dumps({"valid": False, "reason": "非新开单"},
                                     ensure_ascii=False)
            else:   # 有效开单：抽取字段故意与正则不同，验证模型优先
                content = json.dumps(
                    {"valid": True, "coin": "ETH", "direction": "short",
                     "entry": [1510, 1520], "sl": 1560, "tp": [1450],
                     "reason": "新开单"}, ensure_ascii=False)
            body = json.dumps({"choices": [{"message":
                                            {"content": content}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers(); self.wfile.write(body)
            return
        content = json.dumps({"side": "左侧", "verdict": "谨慎可行",
                              "reason": "关键位埋伏，盈亏比达标",
                              "risk": "跌破关键位失效", "suggested_sl": None,
                              "ref_tp": 47500, "rr": 1.8}, ensure_ascii=False)
        body = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.end_headers(); self.wfile.write(body)

srv = HTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
cfg = {"llm_base_url": f"http://127.0.0.1:{srv.server_port}/v1",
       "llm_api_key": "test", "llm_model": "mock-model-1",
       "llm_prompt": "test", "proxy": ""}
async def llm_checks():
    models = await llm.list_models(cfg)
    assert models == ["mock-model-1"], models
    out = await llm.analyze(cfg, {"source_name": "测试", "coin": "BTC",
                                  "direction": "long", "entry": [45000],
                                  "sl": 44000, "tp": [47500], "price": 46000,
                                  "dist_pct": 2.22, "raw_text": t})
    assert out["verdict"] == "谨慎可行" and out["rr"] == 1.8, out
asyncio.run(llm_checks())
print("llm mock ok")

# 4b) streaming chat + context
async def chat_checks():
    sig = {"source_name": "测试", "coin": "BTC", "direction": "long",
           "entry": [45000], "sl": 44000, "tp": [47500], "price": 46000,
           "dist_pct": 2.22, "raw_text": t,
           "analysis": {"side": "左侧", "verdict": "谨慎可行", "reason": "x"}}
    ctx = llm.chat_context(sig)
    assert "45000" in ctx and "谨慎可行" in ctx and t[:10] in ctx
    parts = []
    async for d in llm.chat_stream(cfg, [{"role": "user", "content": "止损为什么放这里"}]):
        parts.append(d)
    assert "".join(parts) == "止损放在关键位外侧。", parts
asyncio.run(chat_checks())
print("llm chat stream ok")

# 5) db pipeline: insert -> board -> dismiss
now = time.time()
assert db.insert({"id": "tg:test:1", "source": "tg", "source_name": "测试群",
                  "raw_text": t, "signal_time": now, **p})
assert not db.insert({"id": "tg:test:1", "source": "tg", "signal_time": now})
assert db.insert({**ks, "signal_time": now})
ids = [s["id"] for s in db.board()]
assert "tg:test:1" in ids and "kol:x1" in ids, ids
db.dismiss("tg:test:1")
assert "tg:test:1" not in [s["id"] for s in db.board()]
print("db pipeline ok")

# 6) chat storage
db.chat_add("kol:x1", "user", "为什么判左侧？")
db.chat_add("kol:x1", "assistant", "因为逆势埋伏关键位。")
hist = db.chat_list("kol:x1")
assert [m["role"] for m in hist] == ["user", "assistant"], hist
db.chat_clear("kol:x1")
assert db.chat_list("kol:x1") == []
print("chat storage ok")

# 7) notify decision logic (no real toast off Windows)
fresh = {"id": "tg:n:1", "source": "tg", "source_name": "测试群", "coin": "BTC",
         "direction": "long", "entry": [45000], "sl": 44000, "tp": [47500],
         "raw_text": t, "signal_time": time.time()}
title, body = notify.build_text(fresh)
assert "BTC" in title and "做多" in title and "45000" in body, (title, body)
base = {"notify_enabled": True, "notify_mode": "all",
        "llm_auto_analyze": True, "llm_base_url": "x", "llm_model": "m"}
assert notify.should_notify(base, fresh, "new")
assert not notify.should_notify({**base, "notify_enabled": False}, fresh, "new")
assert not notify.should_notify(base, {**fresh, "signal_time": time.time() - 3600}, "new")
feas = {**base, "notify_mode": "feasible"}
assert not notify.should_notify(feas, fresh, "new")            # waits for AI
assert notify.should_notify(feas, fresh, "analyzed", "谨慎可行")
assert not notify.should_notify(feas, fresh, "analyzed", "不可行")
assert notify.should_notify({**feas, "llm_base_url": ""}, fresh, "new")  # fallback
assert notify.show(fresh, "http://127.0.0.1:8765") is False    # non-Windows skip
print("notify logic ok")

# 8) tray menu spec + pause switch (headless, no pystray needed)
spec = tray.menu_spec(lambda: 1, lambda: 2, lambda: 3, lambda: 4)
labels = [l() if callable(l) else l for l, _, _ in spec]
assert labels == ["打开看板", "停止监控", "打开日志", "退出"], labels
assert spec[0][2] is True
state.set_paused(True)
assert state.is_paused() and spec[1][0]() == "恢复监控"
state.set_paused(False)
assert not state.is_paused() and tray.available() is False     # Linux fallback
print("tray menu ok")

# 9) TG catch-up with mock client (same-client history pull, dedupe)
class FakeMsg:
    def __init__(self, mid, text, ts):
        from datetime import datetime, timezone
        self.id, self.text = mid, text
        self.date = datetime.fromtimestamp(ts, tz=timezone.utc)

class FakeEnt:
    def __init__(self, cid, title, megagroup=False, broadcast=False):
        self.id, self.title = cid, title
        self.megagroup, self.broadcast = megagroup, broadcast

class FakeDialog:
    def __init__(self, ent):
        self.entity, self.name = ent, ent.title

class FakeClient:
    """dialog_club_ids: clubs present in dialog list; fail_ids: chats whose
    history pull raises. Bare PeerChannel resolution always raises, like
    Telethon without a cached access_hash."""
    def __init__(self, dialog_club_ids=None, fail_ids=(), msg_id=101):
        self.dialog_club_ids = (set(tg.CLUB_IDS) if dialog_club_ids is None
                                else set(dialog_club_ids))
        self.fail_ids, self.msg_id = set(fail_ids), msg_id
    def is_connected(self):
        return True
    async def is_user_authorized(self):
        return True
    async def get_entity(self, peer):
        raise ValueError("Could not find the input entity for PeerChannel")
    async def iter_dialogs(self, limit=None, archived=False):
        # Simulate: 汇盈新群 is ARCHIVED (absent from main list),
        # 极客俱乐部 is in the main list.
        for cid in sorted(self.dialog_club_ids):
            is_archived = cid in (6087108316,)
            if is_archived == bool(archived):
                yield FakeDialog(FakeEnt(cid, tg.CLUB_NAMES[cid], megagroup=True))
        if not archived:
            yield FakeDialog(FakeEnt(888, "无关会话"))
    def iter_messages(self, ent, limit=20, filter=None):
        if ent.id in self.fail_ids:
            raise RuntimeError("history pull exploded")
        if filter is not None:  # pinned message (club experience order)
            msgs = [FakeMsg(self.msg_id + 500,
                            "体验单 BTC 做多 限价 45000 止损 44000 止盈 47000",
                            time.time() - 3 * 86400)]
        else:
            msgs = [FakeMsg(self.msg_id, "ETH 做空 挂单 1500 止损 1550 止盈 1400", time.time()),
                    FakeMsg(self.msg_id - 1, "闲聊无信号", time.time())]
        async def gen():
            for m in msgs[:limit]:
                yield m
        return gen()

async def catchup_checks():
    tg._client = FakeClient()
    tg._chats.clear(); tg._entities.clear(); tg._kinds.clear()
    tg._chats[999] = "测试文件夹群"
    tg._entities[999] = FakeEnt(999, "测试文件夹群", broadcast=True)
    got = []
    async def on_new(sid):
        got.append(sid)
    tg._on_new = on_new
    # folder refresh inside catch_up would hit network via mock: stub it
    orig = tg._folder_chats
    tg._folder_chats = lambda client: _empty()
    async def _empty():
        return {}
    try:
        new, err = await tg.catch_up()
    finally:
        tg._folder_chats = orig
    # 1 folder + 2 clubs x (history + pinned) = 5 new; archived club found
    assert new == 5 and err == "", (new, err)
    dg = state.status["tg_diag"]
    assert dg["dialogs_archived"] == 1 and len(dg["club_found"]) == 2, dg
    # 分类计数：2 个俱乐部交流群 + 1 个文件夹发单频道
    assert dg["group_chats"] == 2 and dg["channel_chats"] == 1, dg
    assert dg["group_rejected"] >= 2, dg   # 俱乐部群闲聊被严格规则过滤
    assert any("交流群闲聊过滤" in k for k in dg["reject_reasons"]), dg
    assert dg["inserted"] >= 5 and dg["prefilter_pass"] >= 5, dg
    board_ids = [x["id"] for x in db.board()]
    assert any(i.startswith("tg:6087108316:") for i in board_ids), board_ids
    tg._folder_chats = lambda client: _empty()
    try:
        new2, _ = await tg.catch_up()
    finally:
        tg._folder_chats = orig
    assert new2 == 0, new2
    # club missing from dialog list -> explicit 未加入 note, others still work
    tg._entities.clear(); tg._kinds.clear(); tg._entities[999] = FakeEnt(999, "测试文件夹群", broadcast=True)
    tg._client = FakeClient(dialog_club_ids={1376870783},
                            msg_id=201)
    tg._folder_chats = lambda client: _empty()
    try:
        new3, err3 = await tg.catch_up()
    finally:
        tg._folder_chats = orig
    assert new3 == 3, (new3, err3)          # folder + 1 club x2
    assert "仍未找到俱乐部群" in err3 and "6087108316" in err3 \
        and "已查对话列表" in err3 and "含归档" in err3, err3
    assert "补抓失败" not in err3, err3
    # history pull failure -> failure detail carries chat name + reason
    tg._entities.clear(); tg._kinds.clear(); tg._entities[999] = FakeEnt(999, "测试文件夹群", broadcast=True)
    tg._client = FakeClient(fail_ids={6087108316}, msg_id=301)
    tg._folder_chats = lambda client: _empty()
    try:
        new4, err4 = await tg.catch_up()
    finally:
        tg._folder_chats = orig
    assert new4 == 3, (new4, err4)          # folder + 1 ok club x2
    assert "1 个会话补抓失败" in err4 and "币圈行情学习群" in err4 \
        and "6087108316" in err4 and "history pull exploded" in err4, err4
    tg._client = None
asyncio.run(catchup_checks())
print("tg catch-up ok")

# 9b) realtime handler: chat_id forms (channel -100.., basic group -id,
# folder channel, club) all ingest; unwatched chat ignored
class FakeEvent:
    def __init__(self, chat_id, mid, text):
        self.chat_id = chat_id
        self.message = FakeMsg(mid, text, time.time())
    async def get_chat(self):
        return FakeEnt(abs(self.chat_id), "事件群")

async def handler_checks():
    tg._chats.clear(); tg._kinds.clear()
    tg._kinds[1555001234] = "channel"; tg._kinds[777] = "group"
    tg._chats[1555001234] = "文件夹频道"
    tg._chats[777] = "文件夹基本群"
    before = state.status["tg_diag"]["received"]
    cases = [
        (-1001555001234, 9001),          # channel/supergroup marked id
        (-777, 9002),                # basic group
        (-1001376870783, 9003),      # club supergroup
        (1555001234, 9004),              # bare id form
    ]
    for cid, mid in cases:
        text = ("体验单 BTC 做多 限价 45000 止损 44000" if mid == 9003
                else "BTC 做多 入场 45000 止损 44000 止盈 47000")
        await tg._handle_event(FakeEvent(cid, mid, text))
    await tg._handle_event(FakeEvent(-100424242, 9005,
                                     "BTC 做多 入场 45000 止损 44000"))
    await asyncio.sleep(0.1)   # 入库异步任务完成
    ids = [x["id"] for x in db.board()]
    for want in ("tg:1555001234:9001", "tg:777:9002", "tg:1376870783:9003",
                 "tg:1555001234:9004"):
        assert want in ids, (want, ids)
    assert "tg:424242:9005" not in ids
    await tg._handle_event(FakeEvent(-777, 9006, "BTC 要涨了冲 45000"))
    await asyncio.sleep(0.05)
    assert "tg:777:9006" not in [x["id"] for x in db.board()]
    assert state.status["tg_diag"]["received"] == before + 5
asyncio.run(handler_checks())
print("tg handler forms ok")

# 9c) AI 语义识别流水线（mock 大模型）：有效抽取/无效丢弃/坏JSON/超时/
# 未配置回退/开关关回退/同消息去重不重复调用
async def semantic_checks():
    from datetime import datetime, timezone
    now_dt = datetime.fromtimestamp(time.time(), tz=timezone.utc)
    tg._chats.clear(); tg._kinds.clear(); tg._seen.clear()
    tg._chats[555] = "语义测试频道"; tg._kinds[555] = "channel"
    saved = config._cfg
    base_cfg = dict(config.DEFAULTS)
    base_cfg.update({"llm_base_url": cfg["llm_base_url"],
                     "llm_api_key": "test", "llm_model": "mock-model-1",
                     "llm_semantic_enabled": True, "proxy": ""})
    try:
        config._cfg = dict(base_cfg)
        assert llm.semantic_active(config.load())
        assert llm.recognizer_status(config.load())["mode"] == "ai"
        # 宽松预筛：平仓播报在语义模式下放行送模型（不再靠关键词挡）
        ok_s, _ = candidate_reason("BTC 多单已止盈离场，落袋 30%",
                                   "channel", semantic=True)
        assert ok_s
        ok_s, _ = candidate_reason("今天天气不错", "channel", semantic=True)
        assert not ok_s
        # 有效开单：模型抽取优先于正则（原文 BTC 多 45000，模型 ETH 空）
        calls0 = RECOGNIZE_CALLS["n"]
        assert await tg._ingest(555, "语义测试频道",
                                "BTC 做多 入场 45000 止损 44000 止盈 47500",
                                7001, now_dt)
        sig = db.get("tg:555:7001")
        assert sig["coin"] == "ETH" and sig["direction"] == "short" \
            and sig["entry"] == [1510, 1520] and sig["sl"] == 1560 \
            and sig["tp"] == [1450], sig
        # 同消息重复送达：去重，不重复调用模型
        assert not await tg._ingest(555, "语义测试频道",
                                    "BTC 做多 入场 45000 止损 44000",
                                    7001, now_dt)
        assert RECOGNIZE_CALLS["n"] == calls0 + 1
        # 平仓播报/战绩/广告/纯分析：模型判无效，不上板
        for i, txt in enumerate((
                "BTC 多单已止盈离场，落袋 30% 恭喜跟上",
                "昨日战绩：ETH 空单 1500 完美止盈",
                "注册返佣 70%，进群领策略，BTC 45000",
                "行情分析：BTC 45000 附近震荡，关注 46000 压力")):
            assert not await tg._ingest(555, "语义测试频道", txt,
                                        7010 + i, now_dt), txt
            assert db.get(f"tg:555:{7010 + i}") is None
        # JSON 解析失败：丢弃不上板
        assert not await tg._ingest(555, "语义测试频道",
                                    "坏JSON BTC 做多 45000 止损 44000",
                                    7020, now_dt)
        assert db.get("tg:555:7020") is None
        # 超时：丢弃不上板且释放占位（可重试）
        tg.RECOGNIZE_TIMEOUT = 0.2
        try:
            assert not await tg._ingest(555, "语义测试频道",
                                        "慢响应 BTC 做多 45000 止损 44000",
                                        7021, now_dt)
        finally:
            tg.RECOGNIZE_TIMEOUT = 15
        assert db.get("tg:555:7021") is None
        assert "tg:555:7021" not in tg._seen
        # 未配置接口：自动回退正则（平仓播报被关键词过滤，正常单上板）
        config._cfg = {**base_cfg, "llm_base_url": "", "llm_model": ""}
        assert not llm.semantic_active(config.load())
        st = llm.recognizer_status(config.load())
        assert st["mode"] == "regex" and "未配置" in st["detail"], st
        calls1 = RECOGNIZE_CALLS["n"]
        assert not await tg._ingest(555, "语义测试频道",
                                    "BTC 多单已止盈离场，落袋 30%",
                                    7030, now_dt)
        assert await tg._ingest(555, "语义测试频道",
                                "SOL 做多 入场 180 止损 175 止盈 195",
                                7031, now_dt)
        assert db.get("tg:555:7031")["coin"] == "SOL"
        assert RECOGNIZE_CALLS["n"] == calls1   # 回退不调用模型
        # 开关关闭：同样回退正则
        config._cfg = {**base_cfg, "llm_semantic_enabled": False}
        assert not llm.semantic_active(config.load())
        assert llm.recognizer_status(config.load())["mode"] == "regex"
        assert not await tg._ingest(555, "语义测试频道",
                                    "ETH 平仓了，恭喜跟上的朋友 1500",
                                    7040, now_dt)
        assert RECOGNIZE_CALLS["n"] == calls1
    finally:
        config._cfg = saved
        tg._seen.clear()
asyncio.run(semantic_checks())
print("ai semantic recognize ok")

# 10) one-click clear: board empties, dedupe keeps old signals off,
#     chats go with their signals, new signals still board
from app import main as app_main
now = time.time()
assert db.insert({"id": "tg:clear:1", "source": "tg", "source_name": "测试群",
                  "coin": "BTC", "direction": "long", "entry": [45000],
                  "signal_time": now})
assert db.insert({"id": "kol:clear:1", "source": "kol", "source_name": "某KOL",
                  "coin": "ETH", "direction": "short", "entry": [1500],
                  "signal_time": now})
db.chat_add("tg:clear:1", "user", "这单能追吗？")
before = [s["id"] for s in db.board()]
assert "tg:clear:1" in before and "kol:clear:1" in before, before
resp = asyncio.run(app_main.clear_board())
assert resp["ok"] and resp["cleared"] == len(before), resp
assert db.board() == [], db.board()
assert db.chat_list("tg:clear:1") == []          # no orphan chats
# dedupe: catch-up/polling re-seeing the same ids must not re-board them
assert not db.insert({"id": "tg:clear:1", "source": "tg", "signal_time": now})
assert not db.insert({"id": "kol:clear:1", "source": "kol",
                      "signal_time": now})
assert db.board() == []
# genuinely new signal after clear boards as usual
assert db.insert({"id": "tg:clear:2", "source": "tg", "source_name": "测试群",
                  "coin": "SOL", "direction": "long", "entry": [180],
                  "signal_time": now})
assert [s["id"] for s in db.board()] == ["tg:clear:2"]
# clearing an already-empty board is a no-op returning 0
db.dismiss("tg:clear:2")
assert db.clear_board() == 0 and db.board() == []
print("one-click clear ok")

# 10b) batch dismiss: selected subset removed, rest stay, dedupe holds,
#      chats of deleted go, unknown/already-dismissed ids ignored
for sid, src in (("tg:batch:1", "tg"), ("kol:batch:1", "kol"),
                 ("tg:batch:2", "tg")):
    assert db.insert({"id": sid, "source": src, "source_name": "测试",
                      "coin": "BTC", "direction": "long", "entry": [45000],
                      "signal_time": now})
db.chat_add("tg:batch:1", "user", "这单呢？")
db.chat_add("tg:batch:2", "user", "留着")
assert db.dismiss_batch([]) == 0                       # empty selection
assert db.dismiss_batch(["tg:batch:1", "kol:batch:1",
                         "tg:batch:1", "不存在的id"]) == 2
assert [s["id"] for s in db.board()] == ["tg:batch:2"]
assert db.chat_list("tg:batch:1") == []                # deleted: chat gone
assert db.chat_list("tg:batch:2") != []                # kept: chat stays
assert db.dismiss_batch(["tg:batch:1"]) == 0           # already dismissed
assert not db.insert({"id": "tg:batch:1", "source": "tg",
                      "signal_time": now})             # dedupe: no re-board
assert not db.insert({"id": "kol:batch:1", "source": "kol",
                      "signal_time": now})
# endpoint shape: ids list in, deleted count out; non-list rejected
class _Req:
    def __init__(self, body):
        self._body = body
    async def json(self):
        return self._body
resp = asyncio.run(app_main.dismiss_batch(_Req({"ids": ["tg:batch:2"]})))
assert resp == {"ok": True, "deleted": 1}, resp
assert db.board() == []
bad = asyncio.run(app_main.dismiss_batch(_Req({"ids": "tg:batch:2"})))
assert bad.status_code == 400
print("batch dismiss ok")

# 10c) remove-infeasible: only verdict=不可行 on board goes; feasible /
#      cautious / unanalysed / errored stay; dedupe + chats handled
import json as _json
for sid, src, verdict in (("tg:inf:1", "tg", "不可行"),
                          ("kol:inf:1", "kol", "不可行"),
                          ("tg:inf:2", "tg", "可行"),
                          ("tg:inf:3", "tg", "谨慎可行"),
                          ("tg:inf:4", "tg", None)):
    assert db.insert({"id": sid, "source": src, "source_name": "测试",
                      "coin": "ETH", "direction": "short", "entry": [1500],
                      "signal_time": now})
    if verdict:
        db.update(sid, analysis=_json.dumps({"verdict": verdict},
                                            ensure_ascii=False),
                  analysis_status="done")
db.update("tg:inf:4", analysis=_json.dumps({"error": "接口超时"}),
          analysis_status="error")
db.chat_add("kol:inf:1", "user", "为什么不可行")
resp = asyncio.run(app_main.dismiss_infeasible())
assert resp == {"ok": True, "deleted": 2}, resp
assert sorted(s["id"] for s in db.board()) == \
    ["tg:inf:2", "tg:inf:3", "tg:inf:4"], db.board()
assert db.chat_list("kol:inf:1") == []
assert not db.insert({"id": "tg:inf:1", "source": "tg",
                      "signal_time": now})             # dedupe: no re-board
assert db.dismiss_infeasible() == 0                    # none left
db.clear_board()
assert db.board() == []
print("remove infeasible ok")


# 10d) binance price feed: desired map (multiplier coins), tick parsing,
#      dynamic subscribe/unsubscribe, reconnect, empty board idle
assert feed.desired_map([{"coin": "BTC"}, {"coin": "PEPE"},
                         {"coin": "XAU"}, {"coin": "BTC"}]) == \
    {"BTCUSDT": [("BTC", 1, 0)], "1000PEPEUSDT": [("PEPE", 1000, 0)],
     "XAUUSDT": [("XAU", 1, 0)]}  # XAU subscribes like any coin
assert feed.streams_for({"BTCUSDT"}) == ["btcusdt@aggTrade", "btcusdt@miniTicker"]
_sm = {"BTCUSDT": [("BTC", 1)], "1000PEPEUSDT": [("PEPE", 1000)]}
assert feed.parse_message(
    '{"e":"24hrMiniTicker","s":"BTCUSDT","c":"46000.5"}', _sm) == \
    {"BTC": 46000.5}
assert feed.parse_message(
    {"stream": "1000pepeusdt@miniTicker",
     "data": {"s": "1000PEPEUSDT", "c": "12.5"}}, _sm) == {"PEPE": 0.0125}
assert feed.parse_message(
    '{"e":"aggTrade","s":"BTCUSDT","p":"46001.5","q":"0.1"}', _sm) == \
    {"BTC": 46001.5}   # aggTrade 逐笔价 p
assert feed.FLUSH_SECS == 0.2
assert feed.parse_message('{"result":null,"id":1}', _sm) == {}
assert feed.parse_message("not json", _sm) == {}
# 订阅确认/报错帧须可定位（v4.7 诊断：以前被静默丢弃）
assert feed.parse_control("币安", '{"result":null,"id":1}')[0] == "info"
_err = feed.parse_control(
    "币安", '{"error":{"code":2,"msg":"Invalid request"},"id":3}')
assert _err[0] == "warning" and "code=2" in _err[1], _err
assert feed.parse_control("币安", '{"e":"aggTrade","s":"BTCUSDT","p":"1"}') is None
assert state.status["version"] == state.VERSION

class _FakeWS:
    """Injectable fake connection: queue of frames, records sends."""
    def __init__(self, frames):
        self.frames = list(frames); self.sent = []
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def send(self, raw): self.sent.append(json.loads(raw))
    def __aiter__(self): return self
    async def __anext__(self):
        if self.frames:
            f = self.frames.pop(0)
            if isinstance(f, Exception): raise f
            return f
        await asyncio.sleep(3600)

async def _feed_scenario():
    got = []
    async def on_prices(prices): got.append(dict(prices))
    board = [{"coin": "BTC"}]
    ws1 = _FakeWS(['{"s":"BTCUSDT","c":"46000"}',
                   ConnectionError("drop")])
    ws2 = _FakeWS(['{"s":"BTCUSDT","c":"46100"}',
                   '{"s":"ETHUSDT","c":"1500"}'])
    conns = [ws1, ws2]
    async def factory(proxy):
        if conns: return conns.pop(0)
        raise ConnectionError("still down")
    pf = feed.PriceFeed(on_prices, connect_factory=factory,
                        desired_provider=lambda: feed.desired_map(board),
                        proxy_provider=lambda: "")
    task = asyncio.create_task(pf.run())
    await asyncio.sleep(0.3)
    assert ws1.sent and ws1.sent[0]["method"] == "SUBSCRIBE"
    assert ws1.sent[0]["params"] == ["btcusdt@aggTrade", "btcusdt@miniTicker"], ws1.sent
    assert got and got[0] == {"BTC": 46000.0}, got      # flushed on drop
    # reconnect after backoff(1s): resubscribe current board
    await asyncio.sleep(1.6)
    assert ws2.sent and ws2.sent[0]["method"] == "SUBSCRIBE", ws2.sent
    assert ws2.sent[0]["params"] == ["btcusdt@aggTrade", "btcusdt@miniTicker"], ws2.sent
    board.append({"coin": "ETH"})                        # new coin on board
    await asyncio.sleep(2.2)   # watch tick -> diff subscribe
    methods = [(m["method"], tuple(m["params"])) for m in ws2.sent]
    assert ("SUBSCRIBE", ("ethusdt@aggTrade", "ethusdt@miniTicker")) in methods, methods
    assert state.status["feed"]["connected"] is True
    assert state.status["feed"]["symbols"] == 2
    board.remove({"coin": "BTC"})                        # coin leaves board
    await asyncio.sleep(2.2)
    methods = [(m["method"], tuple(m["params"])) for m in ws2.sent]
    assert ("UNSUBSCRIBE", ("btcusdt@aggTrade", "btcusdt@miniTicker")) in methods, methods
    board.clear()                                        # empty: idle
    await asyncio.sleep(2.2)
    assert state.status["feed"]["state"] == "待订阅", state.status["feed"]
    task.cancel()
    try: await task
    except asyncio.CancelledError: pass
asyncio.run(_feed_scenario())
print("price feed ok")

# 10d2) v4.7: ack 才算已连接; 单币订阅被拒隔离; 全部被拒/无 ack
# 看门狗触发重连并轮换币安备用域名 (用户实测 0 tick 假连接)
async def _feed_ack_scenario():
    async def on_prices(prices, source): pass
    board = [{"coin": "BTC"}, {"coin": "BADCOIN"}]
    # BTC ack(id=1 按字母序 BADCOIN 先订 id=1 被拒, BTC id=2 ack)
    ws = _FakeWS(['{"error":{"code":2,"msg":"Invalid request"},"id":1}',
                  '{"result":null,"id":2}',
                  '{"s":"BTCUSDT","c":"46000"}'])
    async def factory(proxy): return ws
    pf = feed.VenueFeed("币安", on_prices, connect_factory=factory,
                        desired_provider=lambda: feed.desired_map(board),
                        proxy_provider=lambda: "")
    task = asyncio.create_task(pf.run())
    await asyncio.sleep(0.4)
    subs = [m for m in ws.sent if m["method"] == "SUBSCRIBE"]
    assert len(subs) == 2, subs            # 逐币种单独订阅
    st = state.status["feeds"]["币安"]
    assert st["state"] == "已连接" and st["connected"], st
    assert "1 个币种订阅被拒" in st["detail"], st
    assert pf._bad_symbols == {"BADCOINUSDT"}, pf._bad_symbols
    task.cancel()
    try: await task
    except asyncio.CancelledError: pass

    # 全部被拒 -> 抛错重连 + endpoint 轮换到备用域名
    board2 = [{"coin": "BADCOIN"}]
    ws_bad = _FakeWS(['{"error":{"code":2,"msg":"Invalid"},"id":1}'])
    ws_ok = _FakeWS(['{"result":null,"id":1}',
                     '{"s":"BADCOINUSDT","c":"1"}'])
    conns = [ws_bad, ws_ok]
    async def factory2(proxy):
        if conns: return conns.pop(0)
        raise ConnectionError("down")
    pf2 = feed.VenueFeed("币安", on_prices, connect_factory=factory2,
                         desired_provider=lambda: feed.desired_map(board2),
                         proxy_provider=lambda: "")
    task = asyncio.create_task(pf2.run())
    await asyncio.sleep(0.4)
    assert state.status["feeds"]["币安"]["state"] == "REST轮询"
    assert state.status["feeds"]["币安"]["mode"] == "rest"
    assert pf2._endpoint_idx == 1, pf2._endpoint_idx   # 已切下一条线路
    await asyncio.sleep(1.4)                            # backoff 1s 重连
    assert state.status["feeds"]["币安"]["state"] == "已连接"
    task.cancel()
    try: await task
    except asyncio.CancelledError: pass

    # 无 ack 无 tick: 状态停在连接中, 看门狗超时后断开重连
    _old = feed.ACK_TIMEOUT
    feed.ACK_TIMEOUT = 0.1
    try:
        ws_silent = _FakeWS([])
        async def factory3(proxy): return ws_silent
        pf3 = feed.VenueFeed("币安", on_prices,
                             connect_factory=factory3,
                             desired_provider=lambda: feed.desired_map(
                                 [{"coin": "BTC"}]),
                             proxy_provider=lambda: "")
        task = asyncio.create_task(pf3.run())
        await asyncio.sleep(0.4)
        assert state.status["feeds"]["币安"]["state"] == "连接中", \
            state.status["feeds"]["币安"]
        await asyncio.sleep(2.2)        # watch 循环触发看门狗
        assert state.status["feeds"]["币安"]["state"] == "REST轮询"
        assert pf3._endpoint_idx == 1
        task.cancel()
        try: await task
        except asyncio.CancelledError: pass
    finally:
        feed.ACK_TIMEOUT = _old
asyncio.run(_feed_ack_scenario())
print("feed ack/watchdog ok")

# 10d3) v4.8: ack 后 0 tick 看门狗须触发换线路 (旧判定 _last_tick_mono=0
# 恒假, 假连接永不重连); 线路粘性; combined URL; 首帧诊断
assert feed.combined_url({"BTCUSDT", "ETHUSDT"}) == \
    "wss://fstream.binance.com/market/stream?streams=" \
    "btcusdt@aggTrade/btcusdt@miniTicker/" \
    "ethusdt@aggTrade/ethusdt@miniTicker"
assert feed.frame_kind('{"e":"aggTrade","s":"BTCUSDT","p":"1"}') == "aggTrade"
assert feed.frame_kind('{"e":"24hrMiniTicker","s":"BTCUSDT","c":"1"}') == \
    "24hrMiniTicker"
assert feed.frame_kind('{"result":null,"id":1}') == "ack"
assert feed.frame_kind('{"stream":"btcusdt@aggTrade","data":'
                       '{"e":"aggTrade","s":"BTCUSDT","p":"1"}}') == "aggTrade"
assert [r["name"] for r in feed.BINANCE_ROUTES] == [
    "fstream.binance.com 经代理", "币安现货流 stream.binance.com 经代理",
    "fstream.binancefuture.com 经代理",
    "fstream.binance.com 直连", "combined stream 经代理"]
# 合约线路必须走 /market 入口 (旧 /ws 停推 Market 数据只 ack)
for _r in feed.BINANCE_ROUTES:
    if not _r.get("spot"):
        assert "/market/" in _r["url"], _r
assert feed.BINANCE_ROUTES[1]["spot"] is True
assert feed.BINANCE_ROUTES[1]["url"] == "wss://stream.binance.com:9443/ws"

async def _feed_ack_no_tick_scenario():
    async def on_prices(prices, source): pass
    _old = feed.TICK_TIMEOUT
    feed.TICK_TIMEOUT = 0.1
    try:
        # 线路0: ack 后无 tick -> 看门狗换线路1; 线路1 有 tick -> 粘住
        ws_ack_only = _FakeWS(['{"result":null,"id":1}'])
        ws_tick = _FakeWS(['{"result":null,"id":1}',
                           '{"e":"aggTrade","s":"BTCUSDT","p":"46000"}',
                           ConnectionError("drop")])
        ws_tick2 = _FakeWS(['{"result":null,"id":1}',
                            '{"e":"aggTrade","s":"BTCUSDT","p":"46100"}'])
        conns = [ws_ack_only, ws_tick, ws_tick2]
        async def factory(proxy):
            if conns: return conns.pop(0)
            raise ConnectionError("down")
        pf = feed.VenueFeed("币安", on_prices, connect_factory=factory,
                            desired_provider=lambda: feed.desired_map(
                                [{"coin": "BTC"}]),
                            proxy_provider=lambda: "http://127.0.0.1:7890")
        task = asyncio.create_task(pf.run())
        await asyncio.sleep(0.4)
        assert state.status["feeds"]["币安"]["state"] == "已连接"
        await asyncio.sleep(2.2)   # watch 触发 ack-无tick 看门狗
        assert pf._route_idx == 1, pf._route_idx   # 已换现货流线路
        assert state.status["feeds"]["币安"]["state"] == "REST轮询"
        # backoff 后线路1 连接收到 tick; 断开后首败重试同线路 (粘性),
        # 重连成功时 route 仍为 1 且状态已连接
        for _ in range(60):
            await asyncio.sleep(0.2)
            if pf._route_had_tick and \
                    state.status["feeds"]["币安"]["state"] == "已连接" and \
                    pf._route_idx == 1:
                break
        assert pf._route_had_tick is True
        assert pf._route_idx == 1, pf._route_idx
        assert state.status["feeds"]["币安"]["state"] == "已连接"
        task.cancel()
        try: await task
        except asyncio.CancelledError: pass
    finally:
        feed.TICK_TIMEOUT = _old
asyncio.run(_feed_ack_no_tick_scenario())
print("feed ack-no-tick route rotation ok")

# 10e) feed price flush: 状态标注不下板; 状态前进须持续>=1s 确认防插针
assert db.insert({"id": "tg:feed:1", "source": "tg", "source_name": "测试",
                  "coin": "BTC", "direction": "long", "entry": [45000],
                  "sl": 44000, "tp": [47500], "signal_time": now})
_q = state.subscribe()
asyncio.run(app_main.on_feed_prices({"BTC": 46000.0}))
_msg = _q.get_nowait()
assert _msg["event"] == "prices"
assert _msg["data"]["updates"][0]["price"] == 46000.0
assert db.get("tg:feed:1")["price"] == 46000.0
assert db.get("tg:feed:1")["entry_state"] == "未入场"
# 触及入场: 首 tick 待确认, 状态暂不变, 更不下板
asyncio.run(app_main.on_feed_prices({"BTC": 44900.0}))
assert db.get("tg:feed:1")["entry_state"] == "未入场"
assert db.get("tg:feed:1")["dismissed"] == 0
# 价格恢复: 确认计时重置
asyncio.run(app_main.on_feed_prices({"BTC": 45500.0}))
asyncio.run(app_main.on_feed_prices({"BTC": 44900.0}))
assert db.get("tg:feed:1")["entry_state"] == "未入场"
# 持续成立>=1s: 状态前进到已入场并广播, 信号仍在板
_c, _t0 = app_main._feed_state_streak["tg:feed:1"]
app_main._feed_state_streak["tg:feed:1"] = (_c, _t0 - 1.1)
asyncio.run(app_main.on_feed_prices({"BTC": 44800.0}))
assert db.get("tg:feed:1")["entry_state"] == "已入场"
assert db.get("tg:feed:1")["entry_state_at"]
assert db.get("tg:feed:1")["dismissed"] == 0
assert "tg:feed:1" in [x["id"] for x in db.board()]
# 跌破止损同理: 确认后标已止损, 仍不自动移除 (用户手动决定)
asyncio.run(app_main.on_feed_prices({"BTC": 43900.0}))
_c, _t0 = app_main._feed_state_streak["tg:feed:1"]
app_main._feed_state_streak["tg:feed:1"] = (_c, _t0 - 1.1)
asyncio.run(app_main.on_feed_prices({"BTC": 43800.0}))
assert db.get("tg:feed:1")["entry_state"] == "已止损"
assert db.get("tg:feed:1")["dismissed"] == 0
assert "tg:feed:1" in [x["id"] for x in db.board()]
state.unsubscribe(_q)
print("feed flush ok")


# 10f) price source priority 币安 > 欧易 > Bitget (mock three venues)
import httpx as _httpx
_calls = []
def _venue_handler(request):
    host, q = request.url.host, dict(request.url.params)
    _calls.append((host, q.get("symbol") or q.get("instId")))
    if host == "fapi.binance.com":
        if q["symbol"] == "BTCUSDT":
            return _httpx.Response(200, json={"price": "46000"})
        if q["symbol"] == "XAUUSDT":
            return _httpx.Response(200, json={"price": "3670.5"})
        if q["symbol"] == "1000PEPEUSDT":
            return _httpx.Response(200, json={"price": "12.5"})
        return _httpx.Response(400, json={"code": -1121,
                                          "msg": "Invalid symbol."})
    if host == "www.okx.com":
        if q["instId"] == "ONLYOKX-USDT-SWAP":
            return _httpx.Response(200, json={
                "code": "0", "data": [{"last": "3.21"}]})
        if q["instId"] == "NVDA-USDT-SWAP":
            return _httpx.Response(200, json={
                "code": "0", "data": [{"last": "181.2"}]})
        if q["instId"] == "BTC-USDT-SWAP":
            return _httpx.Response(200, json={
                "code": "0", "data": [{"last": "99999"}]})  # must not win
        return _httpx.Response(200, json={"code": "51001", "data": []})
    if host == "api.bitget.com":
        if q["symbol"] == "ONLYBGUSDT":
            return _httpx.Response(200, json={
                "code": "00000", "data": [{"lastPr": "7.65"}]})
        return _httpx.Response(400, json={"code": "40034", "data": []})
    return _httpx.Response(404)
_got = asyncio.run(binance.fetch_prices_with_source(
    ["BTC", "PEPE", "ONLYOKX", "ONLYBG", "NOWHERE", "XAU", "NVDA"],
    transport=_httpx.MockTransport(_venue_handler)))
assert _got["BTC"] == (46000.0, "币安"), _got          # binance priority
assert _got["PEPE"] == (0.0125, "币安"), _got          # multiplier divided
assert _got["ONLYOKX"] == (3.21, "欧易"), _got         # binance miss -> okx
assert _got["ONLYBG"] == (7.65, "Bitget"), _got        # okx miss -> bitget
assert _got["NOWHERE"] == (None, None), _got           # all miss: 无核验
assert _got["XAU"] == (3670.5, "币安"), _got        # TradFi: binance first
assert _got["NVDA"] == (181.2, "欧易"), _got        # binance miss -> okx
assert ("www.okx.com", "BTC-USDT-SWAP") not in _calls  # no needless fallback
assert binance.candidates("PEPE")["欧易"] == \
    [("PEPE-USDT-SWAP", 1), ("1000PEPE-USDT-SWAP", 1000)]
# feed subscribes only binance/unknown-source coins, not okx/bitget ones
_board_src = [{"coin": "BTC", "price_source": "币安"},
              {"coin": "ONLYOKX", "price_source": "欧易"},
              {"coin": "ONLYBG", "price_source": "Bitget"},
              {"coin": "ETH", "price_source": None}]
assert feed.desired_map(_board_src) == \
    {"BTCUSDT": [("BTC", 1, 0)], "ETHUSDT": [("ETH", 1, 0)]}
assert feed.desired_map(_board_src, "欧易") == \
    {"ONLYOKX-USDT-SWAP": [("ONLYOKX", 1, 0)]}
assert feed.desired_map(_board_src, "Bitget") == \
    {"ONLYBGUSDT": [("ONLYBG", 1, 0)]}
# multiplier coin on okx/bitget: plain name first, 1000x divided back
assert feed.desired_map([{"coin": "PEPE", "price_source": "欧易"}], "欧易") == \
    {"PEPE-USDT-SWAP": [("PEPE", 1, 0)],
     "1000PEPE-USDT-SWAP": [("PEPE", 1000, 1)]}
print("price source priority ok")

# 10f2) sticky source: failure != invalid, no label flapping
_mode = {"binance": "ok"}
def _flap_handler(request):
    host, q = request.url.host, dict(request.url.params)
    sym = q.get("symbol") or q.get("instId")
    if host == "fapi.binance.com":
        if _mode["binance"] == "ok":
            return _httpx.Response(200, json={"price": "100"})
        if _mode["binance"] == "timeout":
            raise _httpx.ConnectTimeout("boom", request=request)
        if _mode["binance"] == "ratelimit":
            return _httpx.Response(429, json={"code": -1003})
        return _httpx.Response(400, json={"code": -1121,
                                          "msg": "Invalid symbol."})
    if host == "www.okx.com":
        return _httpx.Response(200, json={"code": "0",
                                          "data": [{"last": "99"}]})
    return _httpx.Response(200, json={"code": "00000",
                                      "data": [{"lastPr": "98"}]})
def _flap(coin="FLAP"):
    return asyncio.run(binance.fetch_prices_with_source(
        [coin], transport=_httpx.MockTransport(_flap_handler)))[coin]
assert _flap() == (100.0, "币安")                 # confirmed binance
_mode["binance"] = "timeout"
assert _flap() == (None, "币安")                  # failure: keep label
_mode["binance"] = "ratelimit"
assert _flap() == (None, "币安")                  # 429: keep label
_mode["binance"] = "ok"
assert _flap() == (100.0, "币安")                 # recovers, same source
_mode["binance"] = "invalid"
assert _flap() == (None, "币安")                  # invalid 1/3: hold
assert _flap() == (None, "币安")                  # invalid 2/3: hold
assert _flap() == (99.0, "欧易")                  # invalid 3/3: demote
# promotion: binance lists it again -> re-probed within PROMOTE_EVERY
_mode["binance"] = "ok"
_promoted = None
for _ in range(binance.PROMOTE_EVERY + 1):
    _promoted = _flap()
    if _promoted[1] == "币安":
        break
assert _promoted == (100.0, "币安"), _promoted
# unconfirmed coin + binance failure: no fallthrough to okx label
_mode["binance"] = "timeout"
assert _flap("NEWCOIN") == (None, None)
_mode["binance"] = "invalid"
assert _flap("NEWCOIN") == (99.0, "欧易")         # explicit invalid demotes
binance.reset_sticky()
print("sticky source ok")

# 10g) okx + bitget feeds: subscribe format, tick parse, heartbeat ping,
#      reconnect resubscribe, plain-name priority, source-filtered flush
_okx_map = {"ONLYOKX-USDT-SWAP": [("ONLYOKX", 1, 0)],
            "PEPE-USDT-SWAP": [("PEPE", 1, 0)],
            "1000PEPE-USDT-SWAP": [("PEPE", 1000, 1)]}
assert feed.parse_ticks("欧易", json.dumps(
    {"arg": {"channel": "tickers", "instId": "ONLYOKX-USDT-SWAP"},
     "data": [{"instId": "ONLYOKX-USDT-SWAP", "last": "3.21"}]}),
    _okx_map) == {"ONLYOKX": (0, 3.21, "ticker")}
assert feed.parse_ticks("欧易", '{"event":"subscribe","arg":{}}',
                        _okx_map) == {}
assert feed.parse_ticks("欧易", "pong", _okx_map) == {}
_bg_map = {"ONLYBGUSDT": [("ONLYBG", 1, 0)]}
assert feed.parse_ticks("Bitget", json.dumps(
    {"action": "update",
     "arg": {"instType": "USDT-FUTURES", "channel": "ticker",
             "instId": "ONLYBGUSDT"},
     "data": [{"instId": "ONLYBGUSDT", "lastPr": "7.65"}]}),
    _bg_map) == {"ONLYBG": (0, 7.65, "ticker")}
assert feed.parse_ticks("Bitget", "pong", _bg_map) == {}

class _FakeWS2(_FakeWS):
    async def send(self, raw):
        # keep text pings verbatim, JSON payloads parsed
        try: self.sent.append(json.loads(raw))
        except Exception: self.sent.append(raw)

async def _venue_scenario(source, board, frames1, frames2, want_sub):
    got = []
    async def on_prices(prices, src): got.append((src, dict(prices)))
    ws1, ws2 = _FakeWS2(frames1), _FakeWS2(frames2)
    conns = [ws1, ws2]
    async def factory(proxy):
        if conns: return conns.pop(0)
        raise ConnectionError("still down")
    vf = feed.VenueFeed(source, on_prices, connect_factory=factory,
                        desired_provider=lambda: feed.desired_map(board,
                                                                  source),
                        proxy_provider=lambda: "", ping_idle=0.4)
    task = asyncio.create_task(vf.run())
    await asyncio.sleep(0.3)
    assert want_sub in ws1.sent, (source, ws1.sent)
    await asyncio.sleep(1.2)          # idle -> text ping heartbeat
    assert "ping" in ws1.sent, (source, ws1.sent)
    assert state.status["feeds"][source]["connected"] is True
    board.clear()                     # venue coins gone -> idle 待订阅
    await asyncio.sleep(2.4)
    assert state.status["feeds"][source]["state"] == "待订阅", \
        state.status["feeds"][source]
    task.cancel()
    try: await task
    except asyncio.CancelledError: pass
    return got

_got_okx = asyncio.run(_venue_scenario(
    "欧易", [{"coin": "ONLYOKX", "price_source": "欧易"}],
    [json.dumps({"data": [{"instId": "ONLYOKX-USDT-SWAP",
                           "last": "3.21"}]}), "pong"],
    [],
    {"op": "subscribe", "args": [{"channel": "tickers",
                                  "instId": "ONLYOKX-USDT-SWAP"}]}))
assert ("欧易", {"ONLYOKX": 3.21}) in _got_okx, _got_okx
_got_bg = asyncio.run(_venue_scenario(
    "Bitget", [{"coin": "ONLYBG", "price_source": "Bitget"}],
    [json.dumps({"action": "snapshot",
                 "data": [{"instId": "ONLYBGUSDT", "lastPr": "7.65"}]}),
     "pong"],
    [],
    {"op": "subscribe", "args": [{"instType": "USDT-FUTURES",
                                  "channel": "ticker",
                                  "instId": "ONLYBGUSDT"}]}))
assert ("Bitget", {"ONLYBG": 7.65}) in _got_bg, _got_bg
# summary pill state aggregates venues
assert set(state.status["feed"]["venues"]) >= {"欧易", "Bitget"}

# reconnect: drop -> backoff -> resubscribe on okx
async def _okx_reconnect():
    board = [{"coin": "ONLYOKX", "price_source": "欧易"}]
    ws1 = _FakeWS2([ConnectionError("drop")])
    ws2 = _FakeWS2([json.dumps(
        {"data": [{"instId": "ONLYOKX-USDT-SWAP", "last": "3.30"}]})])
    conns = [ws1, ws2]
    async def factory(proxy):
        if conns: return conns.pop(0)
        raise ConnectionError("still down")
    async def on_prices(prices, src): pass
    vf = feed.VenueFeed("欧易", on_prices, connect_factory=factory,
                        desired_provider=lambda: feed.desired_map(board,
                                                                  "欧易"),
                        proxy_provider=lambda: "")
    task = asyncio.create_task(vf.run())
    await asyncio.sleep(0.3)
    assert state.status["feeds"]["欧易"]["state"] == "已断开"
    await asyncio.sleep(1.6)          # backoff 1s -> reconnect+resubscribe
    assert ws2.sent and ws2.sent[0]["op"] == "subscribe", ws2.sent
    assert state.status["feeds"]["欧易"]["connected"] is True
    task.cancel()
    try: await task
    except asyncio.CancelledError: pass
asyncio.run(_okx_reconnect())

# feed flush respects source assignment: okx tick must not touch a
# binance-sourced signal of the same coin, and vice versa
assert db.insert({"id": "tg:feed:okx", "source": "tg", "source_name": "测试",
                  "coin": "ONLYOKX", "direction": "long", "entry": [3.0],
                  "sl": 2.5, "tp": [4.0], "signal_time": now,
                  "price_source": "欧易"})
asyncio.run(app_main.on_feed_prices({"ONLYOKX": 3.21}, "欧易"))
assert db.get("tg:feed:okx")["price"] == 3.21
assert db.get("tg:feed:okx")["price_source"] == "欧易"
asyncio.run(app_main.on_feed_prices({"ONLYOKX": 9.99}, "币安"))
assert db.get("tg:feed:okx")["price"] == 3.21   # stale binance tick ignored
db.clear_board()
print("okx/bitget feeds ok")


# 12) 日志定时清理：只删过期/超限轮转日志，不碰配置/数据库/会话/当前日志
import tempfile
with tempfile.TemporaryDirectory() as td:
    now_ts = time.time()
    def _mk(name, age_days, size=100):
        path = os.path.join(td, name)
        with open(path, "wb") as f:
            f.write(b"x" * size)
        t = now_ts - age_days * 86400
        os.utime(path, (t, t))
        return path
    _mk("app.log", 30)                 # 当前日志：再旧也不删
    _mk("app.log.1", 8)                # 过期轮转 -> 删
    _mk("app.log.2", 1)                # 未过期 -> 留
    _mk("other.log.3", 10)             # 其他旧轮转 -> 删
    _mk("config.json", 30)             # 配置不碰
    _mk("signals.db", 30)              # 数据库不碰
    _mk("tg.session", 30)              # 会话不碰
    stats = logclean.cleanup_logs(td, keep_days=7, now=now_ts)
    left = sorted(os.listdir(td))
    assert left == ["app.log", "app.log.2", "config.json",
                    "signals.db", "tg.session"], left
    assert sorted(stats["deleted"]) == ["app.log.1", "other.log.3"], stats
    # 总量上限：未过期但超限时从最旧轮转开始删，当前日志保留
    _mk("app.log.1", 2, size=5000)
    _mk("app.log.3", 3, size=5000)
    stats = logclean.cleanup_logs(td, keep_days=7, max_total_bytes=6000,
                                  now=now_ts)
    left = sorted(os.listdir(td))
    assert "app.log" in left and "app.log.3" not in left, left
    assert stats["total_bytes"] <= 6000, stats
print("log cleanup ok")

# 13) 自建图表 K 线：三家格式解析 + 命名映射 + 错误分类（mock 接口）
assert chart.normalize_coin("btc/usdt") == "BTC"
assert chart.normalize_coin("1000PEPE") == "PEPE"
assert chart.normalize_coin("") == "BTC"
_bn_rows = [[1700000000000, "46000", "46100", "45900", "46050", "12.5", 0],
            [1700000900000, "46050", "46200", "46000", "46150", "9", 0]]
assert chart.parse_binance_klines(_bn_rows)[0] == {
    "time": 1700000000, "open": 46000.0, "high": 46100.0,
    "low": 45900.0, "close": 46050.0, "volume": 12.5}
# 欧易降序返回 -> 解析后升序
_okx_rows = [["1700000900000", "46050", "46200", "46000", "46150", "9", "0", "0", "0"],
             ["1700000000000", "46000", "46100", "45900", "46050", "12.5", "0", "0", "1"]]
assert [c["time"] for c in chart.parse_okx_candles(_okx_rows)] == \
    [1700000000, 1700000900]
_bg_rows = [["1700000000000", "46000", "46100", "45900", "46050", "12.5", "0"]]
assert chart.parse_bitget_candles(_bg_rows)[0]["close"] == 46050.0
# 倍数币除回信号计价
assert chart.parse_binance_klines(
    [[1700000000000, "12", "13", "11", "12.5", "100", 0]], divisor=1000
)[0]["close"] == 0.0125

_kcalls = []
def _kline_handler(request):
    host, q = request.url.host, dict(request.url.params)
    _kcalls.append((host, q))
    if host == "fapi.binance.com":
        if q["symbol"] == "BTCUSDT":
            assert q["interval"] == "15m" and q["limit"] == "500"
            return _httpx.Response(200, json=_bn_rows)
        if q["symbol"] == "1000PEPEUSDT":
            return _httpx.Response(200, json=[
                [1700000000000, "12", "13", "11", "12.5", "100", 0]])
        return _httpx.Response(400, json={"code": -1121})
    if host == "www.okx.com":
        if q["instId"] == "ETH-USDT-SWAP":
            assert q["bar"] == "1H" and q["limit"] == "300"
            return _httpx.Response(200, json={"code": "0", "data": _okx_rows})
        return _httpx.Response(200, json={"code": "51001", "data": []})
    if q["symbol"] == "SOLUSDT":
        assert q["granularity"] == "4H" and q["productType"] == "USDT-FUTURES"
        return _httpx.Response(200, json={"code": "00000", "data": _bg_rows})
    return _httpx.Response(200, json={"code": "40034", "data": []})

_ktransport = _httpx.MockTransport(_kline_handler)
_got = asyncio.run(chart.fetch_klines("BTC", "币安", "15m",
                                      transport=_ktransport))
assert _got["symbol"] == "BTCUSDT" and len(_got["candles"]) == 2, _got
_got = asyncio.run(chart.fetch_klines("PEPE", "币安", "15m",
                                      transport=_ktransport))
assert _got["symbol"] == "1000PEPEUSDT"
assert _got["candles"][0]["close"] == 0.0125, _got
_got = asyncio.run(chart.fetch_klines("ETH", "欧易", "1h",
                                      transport=_ktransport))
assert _got["symbol"] == "ETH-USDT-SWAP" and _got["candles"][0]["time"] == 1700000000
_got = asyncio.run(chart.fetch_klines("SOL", "Bitget", "4h",
                                      transport=_ktransport))
assert _got["symbol"] == "SOLUSDT" and _got["candles"][0]["close"] == 46050.0
# 指定交易所没有该合约 -> ChartError 明说，不擅自换家
try:
    asyncio.run(chart.fetch_klines("NOPE", "欧易", "15m",
                                   transport=_ktransport))
    raise AssertionError("should raise ChartError")
except chart.ChartError as e:
    assert "欧易没有 NOPE" in str(e), e
# 网络失败 -> 请求失败提示（与没有合约区分）
def _boom(request):
    raise _httpx.ConnectError("boom", request=request)
try:
    asyncio.run(chart.fetch_klines(
        "BTC", "币安", "15m", transport=_httpx.MockTransport(_boom)))
    raise AssertionError("should raise ChartError")
except chart.ChartError as e:
    assert "请求失败" in str(e), e
# 指定家网络失败 -> 自动换家兜底，source 为实际来源
def _bn_down(request):
    if request.url.host == "fapi.binance.com":
        raise _httpx.ConnectError("boom", request=request)
    return _kline_handler(request)
_got = asyncio.run(chart.fetch_klines(
    "ETH", "币安", "1h", transport=_httpx.MockTransport(_bn_down)))
assert _got["source"] == "欧易" and _got["requested_source"] == "币安", _got
print("chart klines ok")

# 图表币种行情订阅：watch 币种进对应家 desired 集，别家不订
state.set_chart_watch("ETH", "欧易")
assert "ETH-USDT-SWAP" in feed.desired_map([], "欧易", include_watch=True)
assert "ETH-USDT-SWAP" not in feed.desired_map([], "欧易")
assert "ETHUSDT" not in feed.desired_map([], "币安", include_watch=True)
state.set_chart_watch(None)
print("chart watch ok")

# 11) copy-coin icon present in page
html = open(os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "static", "index.html"), encoding="utf-8").read()
assert "copybtn" in html and "copyCoin" in html and "navigator.clipboard" in html
assert "notify_enabled" in html and "new_tg" in html
assert "tg-diag" in html and "tg_debug_log" in html
assert "llm_semantic_enabled" in html and "llm_recognize_prompt" in html
assert "pill-recognizer" in html and "recognizer" in html
assert "clear-btn" in html and "clearAll" in html and "/api/clear" in html
assert "一键清空" in html and "confirm(" in html
# batch selection hooks: checkbox per card, toolbar, endpoint, empty-state
assert "selbox" in html and "toggleSelect" in html and "SELECTED" in html
assert "batch-bar" in html and "sel-count" in html and "已选" in html
assert "selectAll" in html and "clearSelection" in html
assert "deleteSelected" in html and "/api/dismiss-batch" in html
assert 'id="sel-del-btn" onclick="deleteSelected()" disabled' in html
assert "infeasible-btn" in html and "removeInfeasible" in html
assert "/api/dismiss-infeasible" in html and "移除不可行" in html
# price feed hooks: pill, per-card price/dist anchors, throttled renderer
assert "pill-feed" in html and "行情流" in html
assert "data-price-for" in html and "data-dist-for" in html
assert "onPrices" in html and "applyPrices" in html
assert "addEventListener('prices'" in html
assert "data-source-for" in html and "price_source" in html
# three-venue feed status: pill marks + per-venue overview rows
assert "vmark" in html and "STATUS.feeds" in html
assert "行情流" in html and "走 20 秒轮询兜底" in html
# chart page hooks: self-built chart, local lib, no TradingView embed
assert 'data-view="chart"' in html and "view-chart" in html and "图表" in html
assert "tradingview.com/widgetembed" not in html and "chart-frame" not in html
assert "/static/lightweight-charts.js" in html and "LightweightCharts" in html
assert "chart-coin" in html and "chart-manual" in html and "chart-source" in html
assert "INTERVALS" in html and "setInterval2" in html and "loadChart" in html
assert "openChart" in html and "看图" in html and "/api/klines" in html
assert "/api/chart-watch" in html and "onChartTick" in html
assert "chart-hint" in html and "重试" in html and "chart-legend" in html
assert "drawSignalLines" in html and "createPriceLine" in html
assert "log_retention_days" in html and "日志保留天数" in html
# preset studies: Bollinger Bands + EMA65 + EMA144 + volume toggles persisted
for hook in ("study-bb", "study-ema65", "study-ema144", "study-vol",
             "toggleStudy", "chart-studies", "emaValues", "bollingerValues",
             "applyStudyVisibility"):
    assert hook in html, hook
print("chart studies hooks ok")

# 指标计算 + 币种下拉顺序：node 抽取前端纯函数验算（无 node 则跳过）
import shutil, subprocess, tempfile
_node = shutil.which("node")
if _node:
    _ind = html.split("INDICATORS-BEGIN")[1].split("INDICATORS-END")[0]
    _ind = _ind.split("*/", 1)[1].rsplit("/*", 1)[0]
    _coins_fn = html.split("function chartCoins()")[1].split(
        "function renderChartOptions")[0]
    _js = _ind + "\nconst SIGNALS=[{coin:'XAU',price_source:'欧易'}," \
        "{coin:'BTC',price_source:'Bitget'},{coin:'XAU',price_source:'币安'}];\n" \
        "function chartCoins()" + _coins_fn + """
const closes=Array.from({length:30},(_,i)=>i+1);
const ema=emaValues(closes,3);
console.log(JSON.stringify({emaLast:ema[29],emaFirst:ema[0],
 bb:bollingerValues(closes,20,2).mid[29],
 bbUp:bollingerValues(closes,20,2).up[29],
 bbNull:bollingerValues(closes,20,2).mid[18],coins:chartCoins()}));
"""
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as _f:
        _f.write(_js); _path = _f.name
    _out = subprocess.run([_node, _path], capture_output=True, text=True)
    assert _out.returncode == 0, _out.stderr
    _r = json.loads(_out.stdout)
    # EMA3 on 1..30: seed 1, k=0.5 -> converges to 29 (last close 30, lag 1)
    assert abs(_r["emaLast"] - 29) < 0.01 and _r["emaFirst"] == 1, _r
    # BB20 last window 11..30: mean 20.5, sd=sqrt(33.25)=5.766 -> up 32.03
    assert abs(_r["bb"] - 20.5) < 1e-9, _r
    assert abs(_r["bbUp"] - (20.5 + 2 * 33.25 ** 0.5)) < 1e-9, _r
    assert _r["bbNull"] is None, _r
    # 下拉前两项固定 BTC/ETH（BTC 带看板来源），其后看板币种去重
    assert _r["coins"] == [["BTC", "Bitget"], ["ETH", "币安"],
                           ["XAU", "欧易"]], _r
    print("chart indicators + coin order ok (node)")
else:
    print("node not found, indicator JS check skipped")
print("frontend hooks ok")

# 10g) v4.9: 现货流符号映射 / REST 批量解析 / 流-轮询切换判定 / 退避
_sm9 = feed.spot_symbol_map(feed.desired_map(
    [{"coin": "BTC"}, {"coin": "PEPE"}, {"coin": "XAU"}]))
assert _sm9["BTCUSDT"] == [("BTC", 1, 0)]
assert _sm9["PEPEUSDT"] == [("PEPE", 1, 0)]      # 现货无 1000x 名
assert "1000PEPEUSDT" not in _sm9
# 现货 aggTrade 帧解析与合约同格式
assert feed.parse_ticks("币安",
    '{"e":"aggTrade","s":"PEPEUSDT","p":"0.01"}', _sm9)["PEPE"][1] == 0.01
# REST 全市场批量解析: 倍数币除回, 无此币不凑数
assert binance.parse_ticker_price_list(
    [{"symbol": "BTCUSDT", "price": "46000"},
     {"symbol": "1000PEPEUSDT", "price": "12.5"},
     {"symbol": "ETHUSDT", "price": "3000"}],
    ["BTC", "PEPE", "XAU"]) == {"BTC": 46000.0, "PEPE": 0.0125}
def _fast_handler(request):
    assert request.url.path == "/fapi/v1/ticker/price"
    assert "symbol" not in dict(request.url.params)   # 一次拉全市场
    return _httpx.Response(200, json=[
        {"symbol": "BTCUSDT", "price": "46100"}])
_prices9, _st9 = asyncio.run(binance.fetch_binance_prices_fast(
    ["BTC", "XAU"], transport=_httpx.MockTransport(_fast_handler)))
assert (_prices9, _st9) == ({"BTC": 46100.0}, "ok"), (_prices9, _st9)
_prices9, _st9 = asyncio.run(binance.fetch_binance_prices_fast(
    ["BTC"], transport=_httpx.MockTransport(
        lambda r: _httpx.Response(429, json={}))))
assert (_prices9, _st9) == ({}, "rate_limited")
# 流活判定: 有近期 tick 才算活, REST 模式/过期 tick 都触发轮询兜底
import time as _time9
state.status["feeds"]["币安"] = {"state": "已连接", "connected": True,
    "mode": "spot", "last_tick_at": int(_time9.time())}
assert feed.binance_stream_alive() is True
state.status["feeds"]["币安"]["last_tick_at"] = int(_time9.time()) - 60
assert feed.binance_stream_alive() is False
state.status["feeds"]["币安"] = {"state": "REST轮询", "connected": False,
    "mode": "rest", "last_tick_at": int(_time9.time())}
assert feed.binance_stream_alive() is False
assert feed.LONG_RETRY_SECS == 300
# 全线路失败一轮后长退避: 失败计数达线路数时状态明示 REST 轮询
async def _long_retry_scenario():
    async def on_prices(prices, source): pass
    async def factory(proxy): raise ConnectionError("blackhole")
    pf = feed.VenueFeed("币安", on_prices, connect_factory=factory,
                        desired_provider=lambda: feed.desired_map(
                            [{"coin": "BTC"}]),
                        proxy_provider=lambda: "http://127.0.0.1:7890")
    pf._route_failures = len(feed.BINANCE_ROUTES) - 1
    task = asyncio.create_task(pf.run())
    await asyncio.sleep(0.3)
    st = state.status["feeds"]["币安"]
    assert st["state"] == "REST轮询" and st["mode"] == "rest", st
    assert "5分钟后重试" in st["detail"], st
    assert pf._route_failures == 0       # 已重置, 退避后重新一轮
    task.cancel()
    try: await task
    except asyncio.CancelledError: pass
asyncio.run(_long_retry_scenario())
print("v4.9 spot/rest-fallback ok")
# 前端脚本语法护栏 (v4.10): v4.9 renderLegend 少一个 } 导致整页 JS
# SyntaxError、界面全空点哪没反应。自测环境无 JS 引擎, 用括号配平
# 计数兜底拦截此类缺括号 (模板字符串 ${} 与字符串内括号在本文件
# 恰好自配平, 历史版本均相等)。
import re as _re10
_html10 = open(os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "static", "index.html"),
    encoding="utf-8").read()
_js10 = _re10.findall(r"<script>(.*?)</script>", _html10, _re10.S)[-1]
for _a, _b in (("{", "}"), ("(", ")"), ("[", "]")):
    assert _js10.count(_a) == _js10.count(_b), \
        (_a, _js10.count(_a), _b, _js10.count(_b))
assert "safeCard" in _js10 and "refresh failed" in _js10
print("v4.10 frontend syntax guard ok")

# v4.11: technicalindicators 本地打包 + MACD 副图 hooks + 口径核对
_static11 = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "static")
_lib11 = os.path.join(_static11, "technicalindicators.js")
assert os.path.isfile(_lib11) and os.path.getsize(_lib11) > 40000
_lib_src11 = open(_lib11, encoding="utf-8").read()
assert "MIT License" in _lib_src11 and "Anand Aravindan" in _lib_src11
assert "/static/technicalindicators.js" in _html10
_main11 = open(os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "app", "main.py"), encoding="utf-8").read()
assert '@app.get("/static/technicalindicators.js")' in _main11
for _hook11 in ("study-macd", "macd-box", "macd-legend", "macd-wrap",
                "ensureMacdChart", "setMacdData", "syncCrosshair",
                "syncMacdRange", "macdCalc", "macdValues",
                "bollingerCalc", "MACD(12,26,9)"):
    assert _hook11 in _html10, _hook11
assert "'macd'" in _html10.split("STUDY_KEYS=")[1].split(";")[0]
if _node:
    _ind11 = _html10.split("INDICATORS-BEGIN")[1].split("INDICATORS-END")[0]
    _ind11 = _ind11.split("*/", 1)[1].rsplit("/*", 1)[0]
    _js11 = """
const fs=require('fs'),vm=require('vm');
const s={console};s.window=s;vm.createContext(s);
vm.runInContext(fs.readFileSync(process.argv[2],'utf8'),s);
const bollingerbands=s.bollingerbands, macd=s.macd;
""" + _ind11 + """
let seed=42;const rnd=()=>{seed=(seed*1103515245+12345)%2147483648;
 return seed/2147483648;};
const closes=[];let p=47890;
for(let i=0;i<500;i++){p*=(1+(rnd()-0.495)*0.004);closes.push(p);}
const bbLib=bollingerCalc(closes),bbHand=bollingerValues(closes,20,2);
let bbDiff=0;for(let i=0;i<500;i++){if(bbHand.mid[i]==null)continue;
 bbDiff=Math.max(bbDiff,Math.abs(bbLib.up[i]-bbHand.up[i]),
  Math.abs(bbLib.mid[i]-bbHand.mid[i]),Math.abs(bbLib.lo[i]-bbHand.lo[i]));}
const mLib=macdCalc(closes),mHand=macdValues(closes);
let difTail=0,histTail=0;
for(let i=400;i<500;i++){
 difTail=Math.max(difTail,Math.abs(mLib.dif[i]-mHand.dif[i]));
 histTail=Math.max(histTail,Math.abs(mLib.hist[i]-mHand.hist[i]));}
console.log(JSON.stringify({bbDiff,difTail,histTail,
 difNull24:mLib.dif[24],dif25:mLib.dif[25]!=null,
 deaNull32:mLib.dea[32],dea33:mLib.dea[33]!=null,
 histLast:mLib.hist[499],len:mLib.dif.length}));
"""
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as _f:
        _f.write(_js11); _path11 = _f.name
    _out11 = subprocess.run([_node, _path11, _lib11],
                            capture_output=True, text=True)
    assert _out11.returncode == 0, _out11.stderr
    _r11 = json.loads(_out11.stdout)
    # 布林切库逐值一致; MACD 尾部与手写标准递推一致 (预热段除外)
    assert _r11["bbDiff"] < 1e-9, _r11
    assert _r11["difTail"] < 1e-6 and _r11["histTail"] < 1e-6, _r11
    # 库版 MACD 对齐: DIF 自第 26 根 (idx25), DEA/HIST 自第 34 根 (idx33)
    assert _r11["difNull24"] is None and _r11["dif25"], _r11
    assert _r11["deaNull32"] is None and _r11["dea33"], _r11
    assert _r11["len"] == 500 and _r11["histLast"] is not None, _r11
    # 库缺失回退手写: 不加载库时 macdCalc/bollingerCalc 仍出数
    _js11b = _ind11 + """
const closes=Array.from({length:60},(_,i)=>100+Math.sin(i/5)*3+i*0.1);
const m=macdCalc(closes),b=bollingerCalc(closes);
console.log(JSON.stringify({dif:m.dif[59],hist:m.hist[59],mid:b.mid[59]}));
"""
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as _f:
        _f.write(_js11b); _path11b = _f.name
    _out11b = subprocess.run([_node, _path11b], capture_output=True, text=True)
    assert _out11b.returncode == 0, _out11b.stderr
    _r11b = json.loads(_out11b.stdout)
    assert all(v is not None for v in _r11b.values()), _r11b
    print("v4.11 technicalindicators + MACD ok (node)")
else:
    print("node not found, v4.11 indicator check skipped")

# v4.12: 主图/MACD 副图拖拽分隔条 hooks + 比例钳制
for _hook12 in ("chart-splitter", "initChartSplitter", "applyChartSplit",
                "clampMacdRatio", "chart-macd-ratio", "MACD_RATIO_DEFAULT",
                "dblclick", "pointerdown"):
    assert _hook12 in _html10, _hook12
assert "Math.min(0.6,Math.max(0.15" in _html10
print("v4.12 chart splitter hooks ok")
assert "--panel:" in _html10 and "backdrop-filter" in _html10
assert "tabular-nums" in _html10 and "::-webkit-scrollbar" in _html10
# v4.13: 大价格前移 + 图表自由缩放/平移 + 跟随逻辑
for _hook13 in ("chartBackToLatest", "回到最新", "handleScale",
                "axisPressedMouseMove", "pressedMouseMove", "pinch",
                "kineticScroll", "_follow", "dblclick"):
    assert _hook13 in _html10, _hook13
assert _html10.index('id="chart-last-wrap"') < _html10.index('id="chart-manual"')
assert "margin-left:auto;text-align:right" not in _html10
print("v4.13 chart price-front + free zoom/pan hooks ok")
# v4.14: 自由双轴拖拽 (库升级 v5 + 自研拖拽 + tick 增量更新)
for _hook14 in ("initFreeDrag", "setVisibleRange", "getVisibleRange",
                "setAutoScale", "CandlestickSeries", "HistogramSeries",
                "LineSeries", "addSeries", "grabbing", "updateLastPoint",
                "pressedMouseMove:false"):
    assert _hook14 in _html10, _hook14
assert "addCandlestickSeries" not in _html10
assert "addLineSeries" not in _html10
_lib = open(os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "static", "lightweight-charts.js"),
    encoding="utf-8", errors="ignore").read(400)
assert "v5.0.8" in _lib, _lib[:200]
print("v4.14 free two-axis drag hooks ok")
# v4.15: Y 轴滚轮缩放 (价格轴滚轮 / Ctrl+滚轮, 主副图独立)
for _hook15 in ("initYZoom", "chart-ops-hint", "ctrlKey", "shiftKey",
                "capture:true", "coordinateToPrice", "缩放价格"):
    assert _hook15 in _html10, _hook15
assert _html10.count("initYZoom(box,()") == 2
print("v4.15 Y-axis wheel zoom hooks ok")

# v4.16: 分析提示词 V2 + 指标数据喂入 + 卡片新字段
assert state.VERSION == "4.31", state.VERSION
_prompt = config.DEFAULT_PROMPT
for _field in ("side", "market_state", "verdict", "score", "confidence",
               "reason", "risk", "entry_status", "suggested_entry",
               "suggested_sl", "ref_tp", "tp2", "tp3", "rr", "rr_type",
               "analysis_flags"):
    assert f'"{_field}"' in _prompt, _field
for _kw in ("不得因为带单者", "强制否决",
            "左侧", "右侧", "TP1", "不得虚构", "100分制"):
    assert _kw in _prompt, _kw
assert len(_prompt) < 3500, len(_prompt)  # 精简版, 非原文 6000+ 字
# 指标逐值核对: 已知序列手算期望
_closes = [float(i) for i in range(1, 61)]  # 1..60 线性上涨
_ema = indicators.ema_values(_closes, 12)
_k = 2 / 13
_e = _closes[0]
for _c in _closes[1:]:
    _e = _c * _k + _e * (1 - _k)
assert abs(_ema[-1] - _e) < 1e-12
_up, _mid, _lo = indicators.bollinger_values(_closes, 20, 2)
_w = _closes[-20:]
_m = sum(_w) / 20
_sd = (sum((x - _m) ** 2 for x in _w) / 20) ** 0.5  # 总体口径
assert abs(_mid[-1] - _m) < 1e-12 and abs(_up[-1] - (_m + 2 * _sd)) < 1e-12
assert indicators.rsi_values(_closes)[-1] == 100.0  # 全涨 Wilder RSI=100
_flat = [100.0] * 60
_dif, _dea, _hist = indicators.macd_values(_flat)
assert abs(_dif[-1]) < 1e-12 and abs(_hist[-1]) < 1e-12
_candles = [{"time": i, "open": c, "high": c + 1, "low": c - 1,
             "close": c, "volume": 10.0} for i, c in enumerate(_closes)]
assert abs(indicators.atr_values(_candles)[-1] - 2.0) < 1e-9  # TR 恒 2
_summ = indicators.summarize(_candles)
assert _summ["trend"].startswith("多头排列") and _summ["rsi"] == 100.0
assert "RSI14 100" in indicators.format_summary("日线", _summ)
# 无核验币种: 指标缺失说明, 不抛
_ctx = asyncio.run(indicators.market_context(
    {"coin": "FOO", "price_source": None}))
assert "指标数据缺失" in _ctx
# 分析结果归一化: 钳制/枚举降级/旧格式兼容
_norm = llm._norm_analysis({"side": "左侧", "verdict": "可行", "score": 128,
                            "confidence": "很高", "entry_status": "正常",
                            "market_state": "上涨趋势", "rr": "1.8",
                            "suggested_sl": "abc", "analysis_flags": "缺OI"})
assert _norm["score"] == 100 and _norm["confidence"] is None
assert _norm["rr"] == 1.8 and _norm["suggested_sl"] is None
assert _norm["analysis_flags"] == ["缺OI"]
assert llm._norm_analysis({"side": "右侧", "verdict": "谨慎可行",
                           "reason": "旧格式"})["verdict"] == "谨慎可行"
# analyze 全链路 mock: 指标文本进 user 消息, 新字段解析回
import httpx as _httpx
_seen = {}
def _mock_llm(request):
    _seen["body"] = json.loads(request.content)
    return _httpx.Response(200, json={"choices": [{"message": {"content":
        json.dumps({"side": "右侧", "market_state": "上涨趋势",
                    "verdict": "可行", "score": 82, "confidence": "高",
                    "reason": "顺势回踩", "risk": "跌破EMA65失效",
                    "entry_status": "正常", "suggested_entry": None,
                    "suggested_sl": 44000, "ref_tp": 47500, "tp2": 49000,
                    "tp3": None, "rr": 2.5, "rr_type": "原始",
                    "analysis_flags": []}, ensure_ascii=False)}}]})
_cfg16 = {"llm_base_url": "http://mock/v1", "llm_model": "m",
          "llm_api_key": "", "llm_prompt": config.DEFAULT_PROMPT,
          "proxy": ""}
_res16 = asyncio.run(llm.analyze(
    _cfg16, {"coin": "FOO", "direction": "long", "entry": [100],
             "sl": 95, "tp": [115], "price": 101, "price_source": None,
             "dist_pct": 1.0, "source_name": "mock", "raw_text": "x"},
    transport=_httpx.MockTransport(_mock_llm)))
assert _res16["score"] == 82 and _res16["entry_status"] == "正常"
_user_msg = _seen["body"]["messages"][1]["content"]
assert "【指标数据】" in _user_msg and "指标数据缺失" in _user_msg
assert _seen["body"]["messages"][0]["content"] == config.DEFAULT_PROMPT
# 前端 hooks: 卡片新字段/评分排序/恢复默认按钮
for _hook16 in ("评分 ", "置信度", "entry_status", "market_state",
                "analysis_flags", "f-sort", "scoreOf",
                "restoreDefaultPrompt", "恢复默认提示词（V2）",
                "default_llm_prompt", "llm_prompt_is_default"):
    assert _hook16 in _html10, _hook16
print("v4.16 prompt V2 + indicators ok")

# v4.17: 入场状态徽章 + 状态筛选; 12 小时过期保留, 触发类不下板
for _hook17 in ("stateBadge", "stateOf", "f-state", "全部状态",
                "未入场", "已入场", "已止盈", "已止损", "状态未知",
                "data-state-for", "entry_state", "st-total-d",
                "12 小时自动过期", "移除由你决定", "state_changed"):
    assert _hook17 in _html10, _hook17
assert "12 小时内未触发" not in _html10
# 12 小时时间窗仍在: 超龄信号不在板 (无论状态)
assert db.insert({"id": "tg:old:1", "source": "tg", "source_name": "测试",
                  "coin": "ETH", "direction": "long", "entry": [1500],
                  "sl": 1400, "tp": [1700],
                  "signal_time": now - 13 * 3600})
assert "tg:old:1" not in [x["id"] for x in db.board()]
db.dismiss("tg:old:1")
print("v4.17 entry-state badge + filter ok")

# v4.18: 观潮自动登录 (动态发现路径/取 cookie/401 续期/退避/手动兜底)
assert kol.discover_paths(
    ["fetch('/api/quant/auth/login')", '<form action="/auth/signin">',
     "x='/api/v1/auth/logout'"]) == ["/api/quant/auth/login", "/auth/signin"]
_kol_posts = []
def _mock_kol(request):
    path = request.url.path
    if path == "/":
        return _httpx.Response(200, text='<script src="/assets/app.js"></script>')
    if path == "/login":
        return _httpx.Response(404, text="no")
    if path == "/assets/app.js":
        return _httpx.Response(200, text="fetch('/api/quant/auth/login',{method:'POST'})")
    if path == "/api/quant/auth/login":
        _kol_posts.append(path)
        body = json.loads(request.content or b"{}")
        if body.get("email") == "a@b.c" and body.get("password") == "pw":
            return _httpx.Response(200, json={"ok": True}, headers={
                "set-cookie": "observatory_session=abc123; Path=/; HttpOnly"})
        return _httpx.Response(401, json={"detail": "bad"})
    if path == "/api/v1/auth/me":
        cookie = request.headers.get("cookie", "")
        if "observatory_session=abc123" in cookie or \
                "observatory_session=manual123" in cookie:
            return _httpx.Response(200, json={"nickname": "红烧海豹头"})
        return _httpx.Response(401, json={})
    if path == "/api/v1/signals":
        if "observatory_session=abc123" in request.headers.get("cookie", ""):
            return _httpx.Response(200, json=[])
        return _httpx.Response(401, json={})
    return _httpx.Response(404, json={})
_kol_transport = _httpx.MockTransport(_mock_kol)
_saved_cfg = {}
_orig_save = config.save
config.save = lambda updates: _saved_cfg.update(updates)
try:
    kol._cookie = ""; kol._last_auto_attempt = 0
    _cfg_kol = {"kol_email": "a@b.c", "kol_password": "pw",
                "kol_cookie": "", "proxy": ""}
    assert asyncio.run(kol.login(_cfg_kol, transport=_kol_transport,
                                 force=True))
    assert kol._cookie == "observatory_session=abc123"
    assert _saved_cfg["kol_cookie_source"] == "auto"
    assert _saved_cfg["kol_last_login_at"] > 0
    _info = kol.login_info()
    assert _info["ok"] and _info["nickname"] == "红烧海豹头"
    assert _info["cookie_source"] == "auto"
    # 401 自动续期: cookie 过期 -> poll 内重新登录后重试成功
    kol._cookie = "observatory_session=expired"; kol._last_auto_attempt = 0
    async def _noop(_sid):
        pass
    assert asyncio.run(kol.poll_once(_cfg_kol, _noop,
                                     transport=_kol_transport)) == 0
    assert kol._cookie == "observatory_session=abc123"
    assert state.status["kol"]["state"] == "已连接"
    # 退避: 非 force 且刚尝试过 -> 不再打登录接口
    kol._cookie = ""; kol._last_auto_attempt = time.monotonic()
    _before = len(_kol_posts)
    assert not asyncio.run(kol.login(_cfg_kol, transport=_kol_transport))
    assert len(_kol_posts) == _before
    # 手动 cookie 兜底 (无账密)
    kol._cookie = ""
    assert asyncio.run(kol.login(
        {"kol_email": "", "kol_password": "", "kol_cookie": "manual123",
         "proxy": ""}, transport=_kol_transport))
    assert state.status["kol"]["cookie_source"] == "manual"
    # 自动失败诊断: 路径与状态码进 diag, 不含密码
    kol._cookie = ""; kol._last_auto_attempt = 0
    assert not asyncio.run(kol.login(
        {"kol_email": "a@b.c", "kol_password": "wrong", "kol_cookie": "",
         "proxy": ""}, transport=_kol_transport, force=True))
    _diag = kol.login_info()["diag"]
    assert "/api/quant/auth/login" in _diag and "401" in _diag
    assert "wrong" not in _diag
    assert "请检查账密或手动粘贴 cookie" in state.status["kol"]["detail"]
finally:
    config.save = _orig_save
    kol._cookie = ""; kol._last_auto_attempt = 0
for _hook18 in ("测试登录", "kol-login-status", "kol-login-diag",
                "kolLoginStatusText", "当前 cookie 来源", "自动登录"):
    assert _hook18 in _html10, _hook18
print("v4.18 kol auto-login ok")

# v4.19: 观潮登录探测加深 (SPA bundle/chunk 深挖 + 片段诊断 + 405 变体)
# 单元: baseURL 组合 / 模板拼接 / 字符串拼接 / chunk 引用解析
_paths19, _frags19 = kol.scan_texts([
    'const api=axios.create({baseURL:"/api/v2"});'
    'api.post("/quant/auth/login",d);'
    'fetch(`${base}/auth/signin`);const u="/api/"+"v1/auth/login";'])
assert _paths19[0] == "/api/v2/quant/auth/login", _paths19
assert "/auth/signin" in _paths19 and "/api/v1/auth/login" in _paths19
assert any("login" in f for f in _frags19)
assert kol.chunk_urls('import("assets/Login-a1b2.js")',
                      "https://kol.zhixing.icu/assets/index-x.js") == \
    ["https://kol.zhixing.icu/assets/Login-a1b2.js"]
assert kol.extract_js_urls(
    '<link rel="modulepreload" href="/assets/a.js">'
    '<script type="module" src="/assets/main.js"></script>',
    "https://kol.zhixing.icu/login") == [
        "https://kol.zhixing.icu/assets/main.js",
        "https://kol.zhixing.icu/assets/a.js"]
# SPA 场景: 登录路径只藏在懒加载 chunk 里 (baseURL 组合), 主 bundle 无路径
def _mock_spa(request):
    path = request.url.path
    if path == "/":
        return _httpx.Response(200, text=(
            '<link rel="modulepreload" href="/assets/vendor-1.js">'
            '<script type="module" src="/assets/index-2.js"></script>'))
    if path == "/login":
        return _httpx.Response(200, text="<div id=app></div>")
    if path == "/assets/vendor-1.js":
        return _httpx.Response(200, text="export const x=1;")
    if path == "/assets/index-2.js":
        return _httpx.Response(200, text=(
            'const routes=[{path:"/login",'
            'component:()=>import("assets/Login-9f3.js")}];'))
    if path == "/assets/Login-9f3.js":
        return _httpx.Response(200, text=(
            'const api=axios.create({baseURL:"/api/v2"});'
            'export const go=d=>api.post("/quant/auth/login",d);'))
    if path == "/api/v2/quant/auth/login" and request.method == "POST":
        body = json.loads(request.content or b"{}")
        if body.get("email") == "a@b.c" and body.get("password") == "pw":
            return _httpx.Response(200, json={"ok": True}, headers={
                "set-cookie": "observatory_session=spa123; Path=/; HttpOnly"})
        return _httpx.Response(401, json={})
    if path == "/api/v1/auth/me":
        if "observatory_session=spa123" in request.headers.get("cookie", ""):
            return _httpx.Response(200, json={"nickname": "红烧海豹头"})
        return _httpx.Response(401, json={})
    return _httpx.Response(404, json={})
config.save = lambda updates: _saved_cfg.update(updates)
try:
    kol._cookie = ""; kol._last_auto_attempt = 0
    assert asyncio.run(kol.login(_cfg_kol,
                                 transport=_httpx.MockTransport(_mock_spa),
                                 force=True))
    assert kol._cookie == "observatory_session=spa123"
    _diag19 = kol.login_info()["diag"]
    assert "JS 文件: 抓到 3 个" in _diag19, _diag19
    assert "Login-9f3.js" in _diag19
    assert "/quant/auth/login" in _diag19  # 片段原文进诊断
    assert "pw" not in _diag19.replace("Login-9f3", "")
    # 405 变体: /quant/api/auth/login POST 405 (Allow: GET), GET 带参才通
    def _mock_405(request):
        path = request.url.path
        if path in ("/", "/login"):
            return _httpx.Response(200, text="<div id=app></div>")
        if path == "/quant/api/auth/login":
            if request.method == "GET" and \
                    request.url.params.get("email") == "a@b.c" and \
                    request.url.params.get("password") == "pw":
                return _httpx.Response(200, json={"ok": True}, headers={
                    "set-cookie":
                    "observatory_session=get123; Path=/; HttpOnly"})
            return _httpx.Response(405, json={},
                                   headers={"Allow": "GET"})
        if path == "/api/v1/auth/me":
            if "observatory_session=get123" in \
                    request.headers.get("cookie", ""):
                return _httpx.Response(200, json={"nickname": "红烧海豹头"})
            return _httpx.Response(401, json={})
        return _httpx.Response(404, json={})
    kol._cookie = ""; kol._last_auto_attempt = 0
    assert asyncio.run(kol.login(_cfg_kol,
                                 transport=_httpx.MockTransport(_mock_405),
                                 force=True))
    assert kol._cookie == "observatory_session=get123"
    _diag405 = kol.login_info()["diag"]
    assert "405 Allow: GET" in _diag405, _diag405
    assert "GET /quant/api/auth/login (get) -> 200" in _diag405
    assert "password=pw" not in _diag405 and " pw" not in _diag405
finally:
    config.save = _orig_save
    kol._cookie = ""; kol._last_auto_attempt = 0
print("v4.19 kol deep-discovery ok")

# v4.20: 观潮 Flutter 专项探测 (main.dart.js 全文/拆分字符串/字段变体)
assert "F12" in _html10 and "网络（Network）" in _html10
# 单元: 拆分字符串重组 + api 前缀组合 + 关键词上下文脱敏
_dart = ('var A=["https://kol.zhixing.icu/api/v2","auth/","log","in",'
         '"observatory_session","quant"];'
         'function f(){return A[0]+"/"+A[1]+A[2]+A[3]}'
         'var hint="login with pw and a@b.c please";')
_fc, _fp, _fs = kol.flutter_candidates(_dart)
assert "/api/v2" in _fp, _fp
assert "/api/v2/auth/login" in _fc, _fc
_ctx = kol.keyword_contexts(_dart, secrets=("a@b.c", "pw"))
assert _ctx.get("login") and _ctx.get("zhixing"), _ctx.keys()
assert all("a@b.c" not in c and " pw " not in c
           for cs in _ctx.values() for c in cs)
assert all(len(cs) <= 10 for cs in _ctx.values())
# Flutter 场景: 路径拆分藏在 main.dart.js, 字段名须 username 才通
def _mock_flutter(request):
    path = request.url.path
    if path in ("/", "/login"):
        return _httpx.Response(200, text=(
            '<script src="flutter_bootstrap.js"></script>'
            '<script src="main.dart.js"></script>'))
    if path == "/flutter_bootstrap.js":
        return _httpx.Response(200, text="/* flutter */")
    if path == "/main.dart.js":
        return _httpx.Response(200, text=_dart)
    if path == "/api/v2/auth/login" and request.method == "POST":
        body = json.loads(request.content or b"{}")
        if body.get("username") == "a@b.c" \
                and body.get("password") == "pw":
            return _httpx.Response(200, json={"ok": True}, headers={
                "set-cookie":
                "observatory_session=flutter123; Path=/; HttpOnly"})
        return _httpx.Response(422, json={"detail": "username required"})
    if path == "/api/v1/auth/me":
        if "observatory_session=flutter123" in \
                request.headers.get("cookie", ""):
            return _httpx.Response(200, json={"nickname": "红烧海豹头"})
        return _httpx.Response(401, json={})
    return _httpx.Response(404, json={})
config.save = lambda updates: _saved_cfg.update(updates)
try:
    # 已知真实接口第一候选: POST /api/v1/quant/login username 字段,
    # 带 origin/referer; 成功即不跑 Flutter/SPA 探测扫描
    def _mock_known(request):
        path = request.url.path
        if path == "/api/v1/quant/login" and request.method == "POST":
            assert request.headers.get("origin") == \
                "https://kol.zhixing.icu", request.headers
            assert request.headers.get("referer", "").startswith(
                "https://kol.zhixing.icu")
            body = json.loads(request.content or b"{}")
            if body.get("username") == "a@b.c" \
                    and body.get("password") == "pw" \
                    and "email" not in body:
                return _httpx.Response(200, json={"ok": True}, headers={
                    "set-cookie":
                    "observatory_session=known123; Path=/; HttpOnly"})
            return _httpx.Response(401, json={})
        if path == "/api/v1/auth/me":
            if "observatory_session=known123" in \
                    request.headers.get("cookie", ""):
                return _httpx.Response(200, json={"nickname": "红烧海豹头"})
            return _httpx.Response(401, json={})
        return _httpx.Response(404, json={})
    kol._cookie = ""; kol._last_auto_attempt = 0
    assert asyncio.run(kol.login(
        _cfg_kol, transport=_httpx.MockTransport(_mock_known),
        force=True))
    assert kol._cookie == "observatory_session=known123"
    _diag_known = kol.login_info()["diag"]
    assert _diag_known.splitlines()[0] == \
        "POST /api/v1/quant/login (json-user) -> 200，已下发 cookie", \
        _diag_known
    assert "JS 文件" not in _diag_known  # 成功即跳过探测扫描
    assert "pw" not in _diag_known.replace("quant/login", "")
    kol._cookie = ""; kol._last_auto_attempt = 0
    assert asyncio.run(kol.login(
        _cfg_kol, transport=_httpx.MockTransport(_mock_flutter),
        force=True))
    assert kol._cookie == "observatory_session=flutter123"
    _diag20 = kol.login_info()["diag"]
    assert "Flutter 应用: main.dart.js 全文扫描" in _diag20, _diag20
    assert "关键词上下文 [login]" in _diag20
    assert "Flutter api 前缀常量: ['/api/v2']" in _diag20
    assert "POST /api/v2/auth/login (json-user) -> 200" in _diag20
    assert "a@b.c" not in _diag20 and " pw " not in _diag20
    # 全无果: 诊断明确提示 F12 人工抓包
    def _mock_none(request):
        if request.url.path in ("/", "/login"):
            return _httpx.Response(200, text=(
                '<script src="main.dart.js"></script>'))
        if request.url.path == "/main.dart.js":
            return _httpx.Response(200, text="var x=1;")
        return _httpx.Response(404, json={})
    kol._cookie = ""
    assert not asyncio.run(kol._try_auto_login(
        _cfg_kol, transport=_httpx.MockTransport(_mock_none)))
    _diag_none = "\n".join(kol._diag)
    assert "F12" in _diag_none and "网络 (Network)" in _diag_none
    assert "手动粘贴 cookie" in _diag_none
finally:
    config.save = _orig_save
    kol._cookie = ""; kol._last_auto_attempt = 0
print("v4.20 kol flutter-discovery ok")
# v4.21: 实盘监控加仓/快照过滤断言在 parser 段（live_add/live_open 样本）
assert "实盘" in config.DEFAULT_RECOGNIZE_PROMPT
assert "加仓/减仓/平仓/清仓" in config.DEFAULT_RECOGNIZE_PROMPT
print("v4.21 live-position event filter ok")
# v4.22: 实盘动态挂原开仓卡（解析/匹配/孤儿认领/过期回板/前端钩子）
_ev = parse_live_event(live_add)
assert _ev["event"] == "加仓" and _ev["coin"] == "ANT" \
    and _ev["direction"] == "short" and _ev["qty"] == 100 \
    and _ev["price"] == 141.104017 and _ev["pos_from"] == 1277.77 \
    and _ev["pos_to"] == 1377.77 and _ev["avg_price"] == 138.11943198 \
    and _ev["mark_price"] == 141.83 and _ev["pnl"] == -5112.30930091 \
    and _ev["leverage"] == "10x 全仓", _ev
assert parse_live_event(live_open) is None      # 开仓本身不上动态
assert parse_live_event("BTC 46000附近加仓做多 止损45500") is None
_now22 = time.time()
# 原开仓卡（3 天前，已过 12h 下板）+ 加仓动态挂上后回到板上
assert db.insert({"id": "tg:live22:1", "source": "tg",
                  "source_name": "发烧好了呢实盘", "coin": "ANT",
                  "direction": "short", "entry": [137.886],
                  "signal_time": _now22 - 3 * 86400})
assert "tg:live22:1" not in [s["id"] for s in db.board()]
_ins, _att = db.insert_live_event(
    {"id": "tg:live22:2", "source_name": "发烧好了呢实盘",
     "raw_text": live_add, "event_time": _now22, **_ev})
assert _ins and _att == "tg:live22:1", (_ins, _att)
_board22 = {s["id"]: s for s in db.board()}
assert "tg:live22:1" in _board22     # 有新动态，过期卡回板
assert _board22["tg:live22:1"]["live_events"][0]["event"] == "加仓"
# 重复消息去重，不重复挂
_ins, _att = db.insert_live_event(
    {"id": "tg:live22:2", "source_name": "发烧好了呢实盘",
     "raw_text": live_add, "event_time": _now22, **_ev})
assert not _ins and len(db.get("tg:live22:1")["live_events"]) == 1
# 不同频道同币同向不误挂（先存孤儿）
_ins, _att = db.insert_live_event(
    {"id": "tg:live22:3", "source_name": "别的频道", "raw_text": live_add,
     "event_time": _now22, **_ev})
assert _ins and _att is None
# 孤儿认领：加仓先到、开仓卡后入库（补抓乱序）
_ins, _att = db.insert_live_event(
    {"id": "tg:live22:4", "source_name": "熬鹰实盘", "raw_text": live_add,
     "event_time": _now22, **_ev})
assert _ins and _att is None
_sig22 = {"id": "tg:live22:5", "source": "tg", "source_name": "熬鹰实盘",
          "coin": "ANT", "direction": "short", "entry": [140.0],
          "signal_time": _now22 - 3600}
assert db.insert(_sig22)
assert db.attach_orphan_events(_sig22) == 1
assert db.get("tg:live22:5")["live_events"][0]["event"] == "加仓"
# 手动移除的卡不复活：新动态挂不上已 dismiss 的卡
db.dismiss("tg:live22:5")
_ins, _att = db.insert_live_event(
    {"id": "tg:live22:6", "source_name": "熬鹰实盘", "raw_text": live_add,
     "event_time": _now22, **_ev})
assert _ins and _att is None
assert "tg:live22:5" not in [s["id"] for s in db.board()]
# tg 管道：加仓消息走 _prepare 挂卡 + _finish 只刷新不算新信号
async def _live22_checks():
    from datetime import datetime, timezone
    updates = []
    async def _upd(sid):
        updates.append(sid)
    tg._on_update = _upd
    try:
        dt = datetime.fromtimestamp(_now22, tz=timezone.utc)
        assert not await tg._ingest(888, "发烧好了呢实盘",
                                    live_add.replace("加仓", "减仓"),
                                    9001, dt)
        assert updates == ["tg:live22:1"], updates
        evs = db.get("tg:live22:1")["live_events"]
        assert [e["event"] for e in evs] == ["加仓", "减仓"], evs
    finally:
        tg._on_update = None
        tg._seen.pop("tg:888:9001", None)
asyncio.run(_live22_checks())
_html22 = open(os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "static", "index.html"),
    encoding="utf-8").read()
for _hook22 in ("liveHtml", "liveBadge", "实盘动态", "实盘持仓中",
                "实盘已", "live_attached"):
    assert _hook22 in _html22, _hook22
print("v4.22 live-event attach-to-card ok")
# v4.23 SafeXTM 网页监控接入：白名单 + 同流水线入库 + 去重
from app import main as _main23
assert _main23._webmon_allowed("汇盈社区钻石VIP分析群（二群）")
assert _main23._webmon_allowed("汇盈社区零二-梵越老师禁言发单群")
assert not _main23._webmon_allowed("汇盈社区零二-梵越老师内部交流群")
assert not _main23._webmon_allowed("SafeXTM")
async def _web23():
    sid = await tg.ingest_web(
        "汇盈社区零二-梵越老师禁言发单群",
        "汇盈-零贰: [品种] ETH [方向] 空 [位置] 1473附近 止损 1488 止盈 1435",
        "webtest1", time.time())
    assert sid and sid.startswith("safextm:"), sid
    got = db.get(sid)
    assert got["source"] == "safextm" and got["coin"] == "ETH", got
    again = await tg.ingest_web(
        "汇盈社区零二-梵越老师禁言发单群",
        "汇盈-零贰: [品种] ETH [方向] 空 [位置] 1473附近 止损 1488 止盈 1435",
        "webtest1", time.time())
    assert again is None, again
asyncio.run(_web23())
print("v4.23 webmon ingest ok")
print("ALL SELFTESTS PASSED")


# v4.31 市价单入场估算 + 后续补充修正
import httpx as _httpx2
def _pat_handler(request):
    assert "klines" in str(request.url)
    return _httpx2.Response(200, json=[[1700000000000, "10", "11", "9", "10.5", "1", 0]])
_p, _src = asyncio.run(binance.price_at_time(
    "RIVER", 1700000030, transport=_httpx2.MockTransport(_pat_handler)))
assert _p == 10.5 and _src == "币安", (_p, _src)
assert db.insert({"id": "est1", "source": "tg", "source_name": "Seven",
                  "coin": "RIVER", "direction": "short", "entry": [],
                  "raw_text": "#RIVER 市價進空", "signal_time": 1700000030})
db.update("est1", entry="[10.5]", entry_estimated=1)
_merged = db.apply_supplement(
    {"source_name": "Seven", "coin": "RIVER", "direction": "short",
     "entry": [10.2], "sl": 11.0, "tp": [9.0],
     "raw_text": "补充：入场10.2 止损11 止盈9", "signal_time": 1700003600})
assert _merged == "est1", _merged
_row = db.get("est1")
assert _row["entry"] == [10.2] and not _row["entry_estimated"]
assert _row["sl"] == 11.0 and _row["tp"] == [9.0]
# 新单标记不合并
assert db.apply_supplement(
    {"source_name": "Seven", "coin": "RIVER", "direction": "short",
     "entry": [], "sl": 12.0, "tp": [],
     "raw_text": "#RIVER 市價進空 止损12", "signal_time": 1700007200}) is None
print("v4.31 estimated entry ok")
