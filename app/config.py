"""Local config stored in data/config.json (never in repo)."""
import json, os, threading

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(BASE, "data")
os.makedirs(DATA, exist_ok=True)
CFG_PATH = os.path.join(DATA, "config.json")

DEFAULT_PROMPT = """你是一名加密货币合约信号分析员。给你一条带单信号和币安现价，请按以下框架分析：
1. 先分左侧/右侧：右侧=方向与大级别趋势一致或顺势回踩/反弹位；左侧=逆大级别趋势、埋伏在关键支撑/阻力位的限价单。逆势本身不扣分。
2. 右侧看趋势同向、动能是否衰竭、是否追单、盈亏比；左侧看关键位是否真实（前高低/均线/布林轨/整数位重合）、止损是否紧贴位外、衰竭迹象、到第一目标盈亏比是否>=1.5、关键位被有效突破则失效。
3. 缺止损时给出建议止损位；缺止盈时给出参考目标；盈亏比按第一目标计算并注明是否估算。
4. 现价已远离入场或已过止损的，判不可行并说明。
只输出一个 JSON 对象，不要输出其他文字，格式：
{"side":"左侧或右侧","verdict":"可行/谨慎可行/不可行","reason":"一到三句理由","risk":"主要风险与失效条件","suggested_sl":数字或null,"ref_tp":数字或null,"rr":数字或null}"""

DEFAULT_RECOGNIZE_PROMPT = """你是一名加密货币合约信号识别员。给你一条 Telegram 消息（可能来自发单频道或交流群，简体/繁体/口语都有），判断它是否为「新的有效开单信号」：即现在可以据此新开仓的建议，包括限价挂单、市价单、体验单、策略单、布局单，须能看出币种与方向（入场价可以是具体点位、区间，或市价）。

以下一律判无效（valid=false）：
- 平仓/止盈/止损播报、战绩展示、复盘回顾、恭喜跟上类消息（哪怕带币种、方向、价格）；
- 只有行情分析/观点预测、没有具体新开单建议的；
- 广告引流、返佣招募、进群/开户/注册推广；
- 群友闲聊、晒单、口头喊单、提问求助；
- 旧单的跟进说明（移动止损、减仓、持有中）且没有新的开单；
- 看不出币种或方向的。
一条消息先播报平仓、又给出新开单的，按新开单判有效，只抽取新单字段。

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
    "kol_cookie": "",           # manual fallback: paste observatory_session cookie value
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
    "tg_debug_log": False,      # log prefilter-rejected TG candidates to app.log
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
                if k in ("llm_api_key", "tg_api_hash", "kol_password", "lan_password") and v == "":
                    continue
                _cfg[k] = v
        tmp = CFG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CFG_PATH)
        return dict(_cfg)
