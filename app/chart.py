"""TradingView 图表符号映射（按价格来源选交易所永续符号）。

币安 BINANCE:XXXUSDT.P / 欧易 OKX:XXXUSDT.P / Bitget BITGET:XXXUSDT.P
均为 TradingView 上的 USDT 永续符号。倍数币：币安用 1000PEPEUSDT.P，
欧易/Bitget 用 plain 名 PEPEUSDT.P（与价格核验的候选命名一致）。
TradFi（XAU 等）币安有 XAUUSDT 永续，直接 BINANCE:XAUUSDT.P。
"""


def tv_symbol(coin, source="币安"):
    if not coin:
        return "BINANCE:BTCUSDT.P"
    coin = str(coin).strip().upper()
    for suffix in ("/USDT", "USDT", "-USDT"):
        if coin.endswith(suffix) and len(coin) > len(suffix):
            coin = coin[:-len(suffix)]
            break
    base = coin[4:] if coin.startswith("1000") and len(coin) > 4 else coin
    if source == "欧易":
        return f"OKX:{base}USDT.P"
    if source == "Bitget":
        return f"BITGET:{base}USDT.P"
    # 币安：倍数币用 1000x 名（PEPE -> 1000PEPEUSDT.P），其余原名
    from .binance import MULT
    if base in MULT:
        return f"BINANCE:{MULT[base][0]}.P"
    return f"BINANCE:{coin}USDT.P"
