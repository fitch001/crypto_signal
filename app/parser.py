"""TG message prefilter + signal parsing.

Real TG signal posts are far less formal than the original regex assumed:
traditional-Chinese channels write 買入/進場價/停損價/獲利了結, club chats
write informal shorthand like "41-42去多CRCL" / "NEAR 2.42附近空 止损2.45".
The prefilter therefore accepts simplified + traditional + informal
direction wording, and passes a message when any two of
(direction / entry-stop-tp keyword / coin) plus a price-like number are
present. Diagnostics use candidate_reason() to say why a message was
rejected instead of silently dropping it.
"""
import re

DIR_LONG = re.compile(
    r"继续多|繼續多|做多|看多|多单|多單|多头|多頭|long|买入|買入|开多|開多|入多|接多|去多|想多|进多|進多"
    r"|(?:附近|一带|一帶|回踩|反弹|反彈)多|多一下|多头限价|多頭限價", re.I)
DIR_SHORT = re.compile(
    r"继续空|繼續空|做空|看空|空单|空單|空头|空頭|short|卖出|賣出|开空|開空|入空|接空|去空|想空|进空|進空"
    r"|(?:附近|一带|一帶|反弹|反彈|冲高|衝高)空|空一下|空头限价|空頭限價", re.I)
KEYS = re.compile(
    r"入场|入場|进场|進場|开仓|開倉|止损|止損|停损|停損|止盈|獲利了結|获利了结"
    r"|目标|目標|挂单|掛單|限价|限價|体验单|體驗單|市价|市價|接单|接單")
NUM = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?")
COIN = re.compile(r"(?<![A-Za-z0-9])(BTC|ETH|SOL|BNB|XRP|DOGE|ADA|AVAX|LINK|TON|SUI|PEPE|WIF|NEAR|ARB|OP|INJ|TIA|SEI|ORDI|JUP|ENA|ONDO|TAO|FET|RENDER|APT|FIL|ATOM|LTC|BCH|ETC|UNI|AAVE|MKR|SNX|CRV|LDO|GMX|DYDX|IMX|STX|KAS|HBAR|VET|ALGO|FTM|SAND|MANA|AXS|GALA|CHZ|FLOW|EGLD|THETA|XTZ|EOS|NEO|IOTA|ZEC|DASH|XMR|TRX|SHIB|FLOKI|BONK|JASMY|PYTH|WLD|STRK|ZK|BLUR|ENS|COMP|YFI|SUSHI|1INCH|ZIL|BAT|ENJ|HOT|ONE|CELO|KAVA|ROSE|MINA|ANKR|CTSI|SKL|STORJ|GLM|BAND|OCEAN|RSR|NMR|RLC|TRB|AKRO|CTK|DODO|FORTH|GHST|HARD|IRIS|KEEP|KMD|LOOM|MDT|NKN|OGN|OMG|PAXG|PERP|PHA|POLY|POND|POWR|QNT|RAD|REEF|REN|REQ|RIF|RPL|RVN|SC|STMX|STPT|STRAX|SUPER|SYS|TFUEL|TOMO|TROY|TRU|UMA|UTK|VTHO|WAN|WAXP|WIN|WRX|XEM|XVG|YFII|ZEN|ZRX|1000PEPE|1000SHIB|1000FLOKI|1000BONK|1000LUNC|XAU|XAG|WTI|NVDA|TSLA|AAPL|MSFT|AMZN|GOOGL|META|MU|AMD|COIN|MSTR|HYPE|CRCL)(?![A-Za-z0-9])", re.I)
# Generic pair mentions for coins outside the known list: #GENIUS, GENIUS/USDT,
# GENIUSUSDT, #SKHYNIX. Excludes common non-coin tickers via stopword check.
PAIR = re.compile(r"#?([A-Za-z][A-Za-z0-9]{1,14})\s*(?:/\s*USDT|USDT\b)")
HASHTAG = re.compile(r"#([A-Za-z][A-Za-z0-9]{1,14})\b")
COIN_STOP = {"USDT", "USD", "LONG", "SHORT", "SL", "TP", "VIP", "AI", "OK"}
# 交流群（megagroup/基本群）严格规则：群友闲聊、晒单、口头喊单不上板，
# 只认官方单标记，或入场+止损/止盈标签齐全的结构单。俱乐部群原规则
# （体验单/挂单/限价）是此规则子集，统一走交流群口径。
OFFICIAL_RE = re.compile(
    r"体验单|體驗單|挂单|掛單|限价单|限價單|策略单|策略單|布局单|布局單|限价|限價")
ENTRY_LABEL = re.compile(r"入场|入場|进场|進場|开仓|開倉")
SLTP_LABEL = re.compile(r"止损|止損|停损|停損|止盈|獲利了結|获利了结|目标|目標")
# 平仓播报负向过滤（频道/交流群/置顶同规则）：平仓/止盈播报/战绩复盘常带
# 币种+方向+价格，骗过正向预筛。只认「已完成」式表述，裸标签不算——
# 「止盈 47500」「獲利了結價：4.234」是开单点位标签，不能误杀。
CLOSE_RE = re.compile(
    r"平仓播报|平倉播報|已平仓|已平倉|平仓了|平倉了|平仓离场|平倉離場"
    r"|全部平仓|全部平倉|平仓完成|平倉完成|已平(?![仓倉])"
    r"|已止盈|止盈了|止盈离场|止盈離場|止盈完成|全部止盈|完美止盈|成功止盈"
    r"|止盈出局|止盈落袋|目标达成|目標達成|已达目标|已達目標"
    r"|已止损|已止損|止损了|止損了|止损离场|止損離場|止损出局|止損出局"
    r"|已离场|已離場|离场了|離場了|已出局|出局了"
    r"|落袋|恭喜跟上|恭喜跟單|恭喜跟单"
    r"|战绩|戰績|复盘|複盤|昨日策略|上单回顾|上單回顧"
    r"|已获利了结|已獲利了結|获利了结了|獲利了結了|获利离场|獲利離場"
    r"|已减仓|已減倉|减仓了|減倉了|减仓一半|減倉一半"
    r"|已清仓|已清倉|清仓了|清倉了|全部清仓|全部清倉"
    r"|position closed|closed (?:the )?position|tp hit|take.?profit hit",
    re.I)
# 例外放行：先平后开复合消息。平仓播报之后出现官方单标记/入场标签+新点位，
# 或全文有新单标记（新单/反手/接下来…）+入场点位，照常上板。
NEW_ORDER_RE = re.compile(
    r"新单|新單|新开|新開|再开|再開|反手|重新布局|接下来|接下來|下一单|下一單"
    r"|新布局|新策略|新机会|新機會")
ENTRY_WITH_NUM = re.compile(
    r"(?:入场|入場|进场|進場|开仓(?!均价|数量)|開倉(?!均價|數量))[^0-9]{0,12}[0-9]")
# 实盘持仓监控（【币安｜实盘】XXX 这类机器人播报）：一条消息 = 顶部
# 事件段（开仓/加仓/减仓/平仓 + 成交均价 + 仓位变化）+「当前全部
# 持仓」快照段。快照里的开仓均价/标记价格/其他持仓都不是新信号，
# 绝不能解析上板（旧版正则会把快照开仓均价误当入场价）。
# 只有「开仓」是可跟的新市价单（入场=顶部成交均价）；加仓是已有
# 仓位的摊仓动作，没跟原单的人追进去入场逻辑不成立，减仓/平仓/
# 清仓同理，都不是新开单——确定性过滤，不送大模型（省调用也防
# 模型把加仓判成新单）。普通带单的「加仓做多」建议没有实盘监控
# 结构，不受此规则影响，照常走原预筛。
LIVE_HEADER_RE = re.compile(r"【[^】]*(?:实盘|實盤)[^】]*】")
SNAPSHOT_RE = re.compile(r"当前全部持仓|當前全部持倉|全部持仓|全部持倉")
LIVE_EVENT_LINE_RE = re.compile(
    r"(?m)^[^\w\n]{0,6}(开仓|開倉|加仓|加倉|减仓|減倉|平仓|平倉|清仓|清倉)\s*$")
LIVE_EVENT_LABEL_RE = re.compile(
    r"(加仓数量|加倉數量|减仓数量|減倉數量|平仓数量|平倉數量|清仓数量|清倉數量"
    r"|开仓数量|開倉數量)")
_EVENT_NORM = {"開倉": "开仓", "加倉": "加仓", "減倉": "减仓",
               "平倉": "平仓", "清倉": "清仓"}


def strip_snapshot(text):
    """去掉「当前全部持仓」快照段，只留顶部事件段。"""
    m = SNAPSHOT_RE.search(text or "")
    return text[:m.start()] if m else (text or "")


def live_position_event(text):
    """实盘监控播报的事件类型：开仓/加仓/减仓/平仓/清仓/快照，
    不是实盘监控结构返回 None。结构判定：实盘标题，或仓位变化+
    持仓快照，或成交均价+持仓快照，三者居一。"""
    if not text:
        return None
    head = strip_snapshot(text)
    has_snapshot = bool(SNAPSHOT_RE.search(text))
    structured = bool(LIVE_HEADER_RE.search(text)
                      or (has_snapshot and ("仓位变化" in head
                                            or "倉位變化" in head
                                            or "成交均价" in head
                                            or "成交均價" in head)))
    if not structured:
        return None
    m = LIVE_EVENT_LINE_RE.search(head)
    if m:
        return _EVENT_NORM.get(m.group(1), m.group(1))
    m = LIVE_EVENT_LABEL_RE.search(head)
    if m:
        label = _EVENT_NORM.get(m.group(1)[:2], m.group(1)[:2])
        return label
    return "快照" if has_snapshot else None


def _live_num(seg, *labels):
    for label in labels:
        m = re.search(label + r"[^0-9+\-]{0,6}([+\-]?\d[\d,]*(?:\.\d+)?)",
                      seg or "")
        if m:
            try:
                return float(m.group(1).replace(",", ""))
            except ValueError:
                pass
    return None


def parse_live_event(text):
    """解析实盘监控的仓位变动事件（加仓/减仓/平仓/清仓），供挂到
    原开仓卡上显示。非此类事件返回 None。顶部事件段取成交均价/
    数量/仓位变化，快照段只取同币种那一块的开仓均价（新均价）/
    标记价格/浮动盈亏/杠杆，其余持仓不解析。"""
    event = live_position_event(text)
    if event not in ("加仓", "减仓", "平仓", "清仓"):
        return None
    head = strip_snapshot(text)
    coin = find_coin(head)
    lm, sm = DIR_LONG.search(head), DIR_SHORT.search(head)
    direction = None
    if lm and sm:
        direction = "long" if lm.start() <= sm.start() else "short"
    elif lm:
        direction = "long"
    elif sm:
        direction = "short"
    if not coin or not direction:
        return None
    pos_from = pos_to = None
    m = re.search(r"(?:仓位变化|倉位變化)[^0-9]{0,6}([\d,]+(?:\.\d+)?)"
                  r"\s*(?:→|->|➔|至)\s*([\d,]+(?:\.\d+)?)", head)
    if m:
        pos_from = float(m.group(1).replace(",", ""))
        pos_to = float(m.group(2).replace(",", ""))
    out = {"event": event, "coin": coin, "direction": direction,
           "qty": _live_num(head, event + "数量", event + "數量"),
           "price": _live_num(head, "成交均价", "成交均價",
                              "成交价", "成交價"),
           "pos_from": pos_from, "pos_to": pos_to,
           "avg_price": None, "mark_price": None, "pnl": None,
           "leverage": None}
    # 已实现盈亏（平仓播报若带）优先于快照浮动盈亏
    realized = _live_num(head, "已实现盈亏", "已實現盈虧",
                         "实现盈亏", "實現盈虧")
    if realized is not None:
        out["pnl"] = realized
    snap_m = SNAPSHOT_RE.search(text)
    if snap_m:
        snap = text[snap_m.end():]
        # 同币种持仓块：币种：ANTUSDT｜10x 全仓 ... 到下一个币种块
        for block in re.split(r"(?=币种[:：]|幣種[:：])", snap):
            if not re.match(r"(?:币种|幣種)[:：]\s*" + re.escape(coin)
                            + r"(?:USDT|USD)?\b", block, re.I):
                continue
            lev = re.search(r"[｜|]\s*([^\n]+)", block)
            if lev:
                out["leverage"] = lev.group(1).strip()[:20]
            out["avg_price"] = _live_num(block, "开仓均价", "開倉均價")
            out["mark_price"] = _live_num(block, "标记价格", "標記價格")
            if out["pnl"] is None:
                out["pnl"] = _live_num(block, "浮动盈亏", "浮動盈虧")
            break
    return out


def _is_close_broadcast(text):
    """平仓播报且无新开单内容 -> True（不上板）。"""
    m = CLOSE_RE.search(text)
    if not m:
        return False
    after = text[m.end():]
    if OFFICIAL_RE.search(after) or ENTRY_WITH_NUM.search(after):
        return False
    nm = NEW_ORDER_RE.search(text)
    if nm:
        seg = text[nm.end():]
        if (ENTRY_WITH_NUM.search(text) or OFFICIAL_RE.search(seg)
                or ((DIR_LONG.search(seg) or DIR_SHORT.search(seg))
                    and NUM.search(seg))):
            return False
    return True


def find_coin(text):
    m = PAIR.search(text or "")
    if m and m.group(1).upper() not in COIN_STOP:
        return m.group(1).upper()
    m = COIN.search(text or "")
    if m:
        return m.group(1).upper()
    m = HASHTAG.search(text or "")
    if m and m.group(1).upper() not in COIN_STOP:
        return m.group(1).upper()
    return None


def candidate_reason(text: str, kind: str = "channel", pinned: bool = False,
                     semantic: bool = False):
    """Return (is_candidate, reason). kind: "group" 交流群严格预筛，
    "channel" 发单频道放宽预筛（繁体/口语认）。置顶消息同规则，
    不因置顶放宽。Reason explains a rejection for diagnostics.

    semantic=True（AI 语义识别开启时）：预筛只挡明显无关，语义判断交给
    大模型——频道消息只要带币种/方向/点位词与数字（或币种+方向的市价单）
    就送识别，平仓播报/分析/广告由模型判无效，不再靠关键词过滤；
    交流群严格规则保留为预筛（群友闲聊量太大，不逐条送模型）。"""
    if not text or not text.strip():
        return False, "空文本"
    live_event = live_position_event(text)
    if live_event == "开仓":
        return True, ""
    if live_event:
        return False, f"实盘{live_event}过滤（非新开仓）"
    if not semantic and _is_close_broadcast(text):
        return False, "平仓播报过滤"
    has_dir = bool(DIR_LONG.search(text) or DIR_SHORT.search(text))
    has_key = bool(KEYS.search(text))
    has_coin = find_coin(text) is not None
    nums = len(NUM.findall(text))
    if semantic and kind != "group":
        if nums >= 1 and (has_coin or has_dir or has_key):
            return True, ""
        if has_coin and has_dir:      # 市价单可能不带数字
            return True, ""
        if has_coin and re.search(r"市价|市價|体验单|體驗單", text):
            return True, ""           # Seven 式市价体验单，方向交模型判
        return False, "无币种/方向/数字（明显无关）"
    if kind == "group":
        official = bool(OFFICIAL_RE.search(text))
        structured = bool(ENTRY_LABEL.search(text)
                          and SLTP_LABEL.search(text))
        if nums >= 1 and (has_dir or has_coin) and (official or structured):
            return True, ""
        return False, "交流群闲聊过滤（无官方单标记/结构点位）"
    if nums == 0:
        if has_coin and has_dir and re.search(r"市价|市價|体验单|體驗單", text):
            return True, ""           # 市价单无入场价，照常上板
        return False, "无价格数字"
    if has_dir and has_key:
        return True, ""
    if has_dir and has_coin and nums >= 2:
        return True, ""
    if has_key and has_coin and nums >= 2:
        return True, ""
    missing = []
    if not has_dir:
        missing.append("方向词")
    if not has_key:
        missing.append("入场/止损/止盈词")
    if not has_coin:
        missing.append("币种")
    if nums < 2:
        missing.append("第二个数字")
    return False, "缺" + "、".join(missing)


def is_signal_candidate(text: str, kind: str = "channel",
                        pinned: bool = False) -> bool:
    return candidate_reason(text, kind, pinned)[0]


def _nums(s):
    if not s:
        return []
    # 千分位逗号（1,562.36）保留在 token 内稍后去掉；列表分隔逗号
    # （1519,1525 / 99000,101500）切开：逗号后不是恰好3位数字组
    # 或逗号前已有4位以上数字时是分隔符
    out = []
    for x in re.split(r"[-/、，\s—–]+|(?<=\d{4}),(?=\d)|,(?!\d{3}(?:\.\d+)?(?:[^\d]|$))", s):
        x = x.replace(",", "")
        try:
            out.append(float(x))
        except ValueError:
            pass
    return out


def parse(text: str) -> dict:
    # 实盘监控只解析顶部事件段，快照段（开仓均价/其他持仓）不参与
    live_event = live_position_event(text)
    if live_event:
        text = strip_snapshot(text)
    coin = find_coin(text)
    # Direction: earliest direction word wins when both sides appear
    # (e.g. "止损后手准备46666继续空" style follow-ups, or 多空都提的分析帖
    # 以先出现的开单方向为准).
    lm, sm = DIR_LONG.search(text), DIR_SHORT.search(text)
    direction = None
    if lm and sm:
        direction = "long" if lm.start() <= sm.start() else "short"
    elif lm:
        direction = "long"
    elif sm:
        direction = "short"
    if direction is None:
        dm = re.search(r"\[方向\]\s*[:：]?\s*(多|空|做多|做空|long|short)", text, re.I)
        if dm:
            direction = "long" if dm.group(1) in ("多", "做多") or dm.group(1).lower() == "long" else "short"

    def grab(*pats):
        # Try labels in priority order: an explicit 進場價 beats a stray
        # 限價 mention earlier in the text (多頭限價單 槓桿：17倍 ...).
        for pat in pats:
            tok = r"(?:[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)"
            m = re.search(pat + r"[^0-9]{0,6}(" + tok +
                          r"(?:(?:\s*[-/、，—–]\s*|,\s*|\s+)" + tok + r")*)", text)
            if m:
                return m.group(1)
        return None

    if live_event == "开仓":
        # 实盘开仓入场 = 顶部成交均价（不是快照里的开仓均价）
        entry = _nums(grab(r"(?:成交均价|成交均價|成交价|成交價)"))
    else:
        entry = _nums(grab(r"(?:入场价|入場價|进场价|進場價|开仓价|開倉價|挂单价|掛單價)",
                           r"(?:入场|入場|进场|進場|开仓(?!均价|数量)|開倉(?!均價|數量))",
                           r"(?:限价|限價|市价|市價)", r"\[位置\]"))
    sl_list = _nums(grab(r"(?:止损价|止損價|停损价|停損價)",
                         r"(?:止损|止損|停损|停損|SL|sl)", r"\[止笋\]"))
    tp = _nums(grab(r"(?:止盈价|獲利了結價|获利了结价|目标价|目標價)",
                    r"(?:止盈|獲利了結|获利了结|目标|目標|TP|tp)", r"\[止楹\]"))
    return {"coin": coin, "direction": direction, "entry": entry,
            "sl": sl_list[0] if sl_list else None, "tp": tp}
