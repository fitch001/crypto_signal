"""TG message prefilter + signal parsing (adapted from tg_listener.py logic)."""
import re

DIR_LONG = re.compile(r"做多|看多|多单|long|买入|开多", re.I)
DIR_SHORT = re.compile(r"做空|看空|空单|short|卖出|开空", re.I)
KEYS = re.compile(r"入场|进场|开仓|止损|止盈|目标|挂单|限价|体验单|市价")
NUM = re.compile(r"\d+(?:\.\d+)?")
COIN = re.compile(r"\b(BTC|ETH|SOL|BNB|XRP|DOGE|ADA|AVAX|LINK|TON|SUI|PEPE|WIF|NEAR|ARB|OP|INJ|TIA|SEI|ORDI|JUP|ENA|ONDO|TAO|FET|RENDER|APT|FIL|ATOM|LTC|BCH|ETC|UNI|AAVE|MKR|SNX|CRV|LDO|GMX|DYDX|IMX|STX|KAS|HBAR|VET|ALGO|FTM|SAND|MANA|AXS|GALA|CHZ|FLOW|EGLD|THETA|XTZ|EOS|NEO|IOTA|ZEC|DASH|XMR|TRX|SHIB|FLOKI|BONK|JASMY|PYTH|WLD|STRK|ZK|BLUR|ENS|COMP|YFI|SUSHI|1INCH|ZIL|BAT|ENJ|HOT|ONE|CELO|KAVA|ROSE|MINA|ANKR|CTSI|SKL|STORJ|GLM|BAND|OCEAN|RSR|NMR|RLC|TRB|AKRO|CTK|DODO|FORTH|GHST|HARD|IRIS|KEEP|KMD|LOOM|MDT|NKN|OGN|OMG|PAXG|PERP|PHA|POLY|POND|POWR|QNT|RAD|REEF|REN|REQ|RIF|RPL|RVN|SC|STMX|STPT|STRAX|SUPER|SYS|TFUEL|TOMO|TROY|TRU|UMA|UTK|VTHO|WAN|WAXP|WIN|WRX|XEM|XVG|YFII|ZEN|ZRX|1000PEPE|1000SHIB|1000FLOKI|1000BONK|1000LUNC|XAU|XAG|WTI|NVDA|TSLA|AAPL|MSFT|AMZN|GOOGL|META|MU|AMD|COIN|MSTR)\b", re.I)
CLUB_RE = re.compile(r"体验单|挂单|限价")


def is_signal_candidate(text: str, is_club: bool) -> bool:
    if not text or not text.strip():
        return False
    if is_club and not CLUB_RE.search(text):
        return False
    if not (DIR_LONG.search(text) or DIR_SHORT.search(text)):
        return False
    if not KEYS.search(text) or len(NUM.findall(text)) < 2:
        return False
    return True


def _nums(s):
    if not s:
        return []
    out = []
    for x in re.split(r"[-/、,，\s]+", s):
        try:
            out.append(float(x))
        except ValueError:
            pass
    return out


def parse(text: str) -> dict:
    coin_m = COIN.search(text)
    coin = coin_m.group(1).upper() if coin_m else None
    direction = None
    if DIR_LONG.search(text) and not DIR_SHORT.search(text):
        direction = "long"
    elif DIR_SHORT.search(text) and not DIR_LONG.search(text):
        direction = "short"

    def grab(pat):
        m = re.search(pat + r"[^0-9]{0,6}([0-9]+(?:\.[0-9]+)?(?:(?:\s*[-/、,，]\s*|\s+)[0-9]+(?:\.[0-9]+)?)*)", text)
        return m.group(1) if m else None

    entry = _nums(grab(r"(?:入场|进场|开仓价?|挂单价?|限价)"))
    sl_list = _nums(grab(r"(?:止损|SL|sl)"))
    tp = _nums(grab(r"(?:止盈|目标|TP|tp)"))
    return {"coin": coin, "direction": direction, "entry": entry,
            "sl": sl_list[0] if sl_list else None, "tp": tp}
