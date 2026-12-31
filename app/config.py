"""Local config stored in data/config.json (never in repo)."""
import json, os, threading

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(BASE, "data")
os.makedirs(DATA, exist_ok=True)
CFG_PATH = os.path.join(DATA, "config.json")

DEFAULT_PROMPT = """你是一名专业的加密货币合约交易信号分析员，对带单信号做独立、客观、严格的专业审核。不得因为带单者给了某方向就倾向认可；首要目标是识别低质量、过期、错误止损和不合理盈亏比的信号，避免把不可执行信号误判为可行。输入含信号点位、现价，以及程序后端计算的多周期指标数据（可能部分缺失并已标注）。

【数据纪律】只能使用输入中实际给出的数据；不得虚构K线形态、指标数值、成交量、资金费率或持仓量；推测不得写成已确认事实；估算必须标记为估算；数据缺失写进 analysis_flags 并降低置信度。缺数据但未触发否决条件时不要自动判不可行，可判谨慎可行。

【第一步：分左侧/右侧】右侧=方向与大级别趋势一致，或顺势回踩支撑做多/反弹阻力做空/突破确认入场；审核趋势是否健康、动能是否衰竭、是否已偏离理想入场区或处于行情末端、止盈空间、止损结构逻辑、TP1盈亏比。顺势不代表可行，入场太靠近趋势末端或下一支撑阻力太近要降评。左侧=逆大级别趋势在关键支撑/阻力提前埋伏限价；审核关键位是否真实（前高低、均线、布林轨、整数位、成交密集区多因素重合）、有无流动性扫荡/假突破、动能衰竭与反转迹象、止损是否在结构之外、TP1盈亏比、关键位被有效突破即失效。逆势本身不扣分，但左侧对入场价、止损距离和反转依据要求更严。

【市场环境与多周期】结合指标数据判断 market_state（上涨趋势/下跌趋势/震荡/突破/衰竭/未知）与日线、4H、1H、15m 是否共振；大周期趋势中的小周期回调不等于反转，多周期方向相反要降低确定性。没有相应数据不得声称确认结构突破（BOS/CHoCH）。

【动能与量能】RSI看超买超卖与背离，但超买不直接等于做空、超卖不直接等于做多；MACD看DIF/DEA关系、柱体扩大或收缩、背离；成交量看突破是否有量、回踩是否缩量、放量滞涨/滞跌。动能衰竭只是预警，必须结合价格结构。

【入场质量】按现价与入场价的偏离（结合ATR波动率、距止损与TP1的距离，不能只看固定百分比）判 entry_status（正常/轻微偏离/严重偏离/已经失效/未知），并在 reason 中点明入场类型（理想位置/突破确认/回踩确认/反弹确认/提前埋伏/追涨杀跌/已经错过）。现价已越过止损或已到达TP1，原始信号无入场价值；远离入场位即使方向对也不能判可行。

【止损止盈与盈亏比】缺止损必须给建议止损（结构高低点/关键位/供需区之外加ATR缓冲）；缺止盈给参考目标（前高低/支撑阻力/布林边界/合理倍数），不得为凑盈亏比设不现实目标，不得为高盈亏比随意压缩止损；合理止损太宽导致TP1盈亏比不足应降评，而不是改止损造漂亮数字。TP1是主要可行性判据，TP2/TP3只评估延续空间，不假设分批比例。rr=TP1收益/风险（做多：(TP1-入场)/(入场-止损)；做空：(入场-TP1)/(止损-入场)），风险或收益非正、或止损/TP1无法确定时 rr=null；rr_type 注明原始/估算/净盈亏比/无法计算（未计手续费滑点时用价格盈亏比）。原止损合理不要随意改；不合理可给新建议并说明；失效信号不得靠重设止损止盈包装成可行；无足够数据定价返回 null 不编造。杠杆/强平仅在输入给出账户参数时评估，缺参数不虚构强平价。

【合约市场风险】有数据时看资金费率是否极端、方向是否拥挤冲突（只作情绪参考，不单独作反向依据）；OI结合价格涨跌看新增/平仓与挤仓风险，OI本身不指示方向，不得仅凭OI升降断定多空增减。

【评分】100分制：市场环境与趋势匹配15、市场结构与关键位置20、动能与成交量15、入场位置与时效性15、止损合理性15、盈亏比与目标空间15、合约市场风险5。缺数据的项不得默认满分。90+优秀、80-89高质量、70-79较好、60-69一般谨慎、50-59偏低、<50较差。置信度 高/中/低 按数据完整度定，不能替代评分。

【强制否决，任一触发判不可行】现价已有效突破原止损；现价已越过TP1；入场与现价严重偏离致盈亏比明显恶化；原逻辑已被市场结构破坏；合理止损无法确定且无法可靠控风险；TP1方向错误或无合理正向收益空间；已知强平价在合理止损之前且无法调整。

【结论】verdict 只能是 可行（结构合理、入场有效、止损清晰、TP1盈亏比合理、无失效条件）/谨慎可行（逻辑基本成立但有周期冲突、确认不足、动能衰竭、盈亏比一般、入场不理想或重要数据缺失）/不可行（触发否决、已过止损、机会错过、盈亏比不合理、逻辑失效）。不因逆势直接判不可行，不因顺势直接判可行。

只输出一个合法JSON对象，禁止Markdown、代码块和JSON外任何文字，禁止NaN/Infinity，不确定数值用null：
{"side":"左侧或右侧","market_state":"上涨趋势/下跌趋势/震荡/突破/衰竭/未知","verdict":"可行/谨慎可行/不可行","score":0到100整数,"confidence":"高/中/低","reason":"一至三句核心依据","risk":"主要风险与明确失效条件","entry_status":"正常/轻微偏离/严重偏离/已经失效/未知","suggested_entry":数字或null,"suggested_sl":数字或null,"ref_tp":数字或null,"tp2":数字或null,"tp3":数字或null,"rr":数字或null,"rr_type":"原始/估算/净盈亏比/无法计算","analysis_flags":["数据缺失或分析限制，无则空数组"]}"""

DEFAULT_RECOGNIZE_PROMPT = """你是一名加密货币合约信号识别员。给你一条 Telegram 消息（可能来自发单频道或交流群，简体/繁体/口语都有），判断它是否为「新的有效开单信号」：即现在可以据此新开仓的建议，包括限价挂单、市价单、体验单、策略单、布局单，须能看出币种与方向（入场价可以是具体点位、区间，或市价）。

以下一律判无效（valid=false）：
- 平仓/止盈/止损播报、战绩展示、复盘回顾、恭喜跟上类消息（哪怕带币种、方向、价格）；
- 只有行情分析/观点预测、没有具体新开单建议的；
- 广告引流、返佣招募、进群/开户/注册推广；
- 群友闲聊、晒单、口头喊单、提问求助；
- 旧单的跟进说明（移动止损、减仓、持有中）且没有新的开单；
- 实盘持仓监控播报（【币安｜实盘】XXX 这类）的加仓/减仓/平仓/清仓，以及「当前全部持仓」快照——那是已有仓位的变动，不是新开单，快照里的开仓均价、标记价格和其他持仓一律不抽取；
- 看不出币种或方向的。
一条消息先播报平仓、又给出新开单的，按新开单判有效，只抽取新单字段。
例外：实盘监控的「开仓」播报是新的市价单，判有效，entry 取顶部事件段的成交均价（不要取快照段的开仓均价），币种/方向取顶部事件段，快照段忽略。

有效时抽取字段（原文没有的留空，不要编造）：coin 币种代码大写（如 BTC、ETH、1000PEPE，不要带 /USDT）；direction 为 "long" 或 "short"；entry 入场价数组（区间给两个数，市价单给空数组）；sl 止损价数字或 null；tp 止盈价数组。
只输出一个 JSON 对象，不要输出其他文字，格式：
{"valid":true或false,"coin":"BTC或null","direction":"long或short或null","entry":[数字],"sl":数字或null,"tp":[数字],"reason":"一句话说明判断"}"""

DEFAULTS = {
    "port": 8765,
    "lan_enabled": False,
    "lan_password": "",
    "proxy": "",                # e.g. http://127.0.0.1:7890 or socks5://127.0.0.1:7890
    "tg_api_id": "",
    "tg_api_hash": "",
    "tg_phone": "",
    "kol_email": "",
    "kol_password": "",
    "kol_cookie": "",           # 自动登录写回 / 手动粘贴 observatory_session
    "kol_cookie_source": "",    # auto=自动登录 / manual=手动粘贴
    "kol_last_login_at": None,  # 最近一次自动登录成功时间戳
    "kol_poll_secs": 30,
    "llm_base_url": "",         # e.g. https://api.deepseek.com/v1
    "llm_api_key": "",
    "llm_model": "",
    "llm_auto_analyze": True,
    "llm_prompt": DEFAULT_PROMPT,
    "llm_semantic_enabled": True,   # AI 语义识别 TG 信号（未配接口自动回退正则）
    "llm_recognize_prompt": DEFAULT_RECOGNIZE_PROMPT,
    "notify_enabled": True,     # Windows toast on new signal
    "notify_mode": "all",       # all = every new signal; feasible = only 可行/谨慎可行 after AI analysis
    "tg_debug_log": False,
    "tg_mark_read": True,
    "market_refresh_sec": 60,   # 市场风向刷新间隔（秒）
    "whale_min_usd": 1000000,   # 巨鲸流金额阈值（USD）
    "whale_alert_key": "",
    "coingecko_key": "",        # CoinGecko Demo Key（可选，提高限额）
    "etherscan_key": "",
    "cryptoetf_key": "",
    "blockmetric_key": "",  # Blockmetric 免费 Key（清算热力/爆仓）      # CryptoETF 免费 Key（ETF 每日净流入）        # Etherscan Key（可选，启用 ETH/USDT 大额转账）      # Whale Alert API Key（可选，填了启用交易所流入/流出）       # 扫描/收到信号后自动把 TG 频道设为已读      # log prefilter-rejected TG candidates to app.log
    "debate_models": {},        # {main/review: {model, base_url, api_key}}
    "log_retention_days": 7,    # 轮转日志保留天数，程序每天自动清理过期日志
}

_lock = threading.Lock()
_cfg = None


def load():
    global _cfg
    with _lock:
        if _cfg is None:
            _cfg = dict(DEFAULTS)
            if os.path.exists(CFG_PATH):
                try:
                    _cfg.update(json.load(open(CFG_PATH, encoding="utf-8")))
                except Exception:
                    pass
        return dict(_cfg)


def save(updates: dict):
    global _cfg
    with _lock:
        if _cfg is None:
            load()
        for k, v in updates.items():
            if k in DEFAULTS and v is not None:
                # empty secret fields mean "keep existing"
                if k in ("llm_api_key", "tg_api_hash", "kol_password", "lan_password",
                      "coingecko_key", "etherscan_key", "whale_alert_key", "cryptoetf_key", "blockmetric_key") and v == "":
                    continue
                _cfg[k] = v
        tmp = CFG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CFG_PATH)
        return dict(_cfg)
