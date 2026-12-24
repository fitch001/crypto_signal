"""Exchange, market-maker, treasury, and staking address labels + noise classification.

Replaces naive `"未知" not in str(to)` checks in app/market.py.
Supports case-insensitive EVM address matching and owner-name keyword matching.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

# Curated starter set of well-known public addresses (Ethereum mainnet, lowercase).
# Users can extend this via data/address_labels.json without editing code.
KNOWN_EVM_LABELS: dict[str, tuple[str, str]] = {
    # Exchanges
    "0x28c6c06298d514db089934071355e5743bf21d60": ("Binance Hot 14", "exchange"),
    "0x21a31ee1afc51d94c2efccaa2092ad1028285549": ("Binance Hot 15", "exchange"),
    "0xdfd5293d8e347dfe59e90efd55b2956a1343963d": ("Binance Hot 16", "exchange"),
    "0xf977814e90da44bfa03b6295a0616a897441acec": ("Binance Cold 20", "exchange"),
    "0x6cc5f688a315f3dc28a7781717a9a798a59fda7b": ("OKX Hot", "exchange"),
    "0xa9d1e08c7793af67e9d92fe308d5697fb81d3e43": ("Coinbase 10", "exchange"),
    "0x71660c4005ba85c37ccec55d0c4493e66fe775d3": ("Coinbase 1", "exchange"),
    "0x267be1c1d684f78cb4f6a176c4911b741e4ffdc0": ("Kraken 4", "exchange"),
    "0x1151314c646ce4e0efd76d1af4760ae66a9fe30f": ("Bitfinex", "exchange"),
    "0xf89d7b9c864f589bbf53a82105107622b35eaa40": ("Bybit Hot", "exchange"),
    # Treasuries / Stablecoin issuers
    "0x5754284f345afc66a98fbb0a0afe71e0f007b949": ("Tether Treasury", "treasury"),
    "0xc6cde7c39eb2f0f0095f41570af89efc2c1ea828": ("Tether Deployer", "treasury"),
    "0x55fe002aeff02f77364de339a1292923a15844b8": ("Circle Treasury", "treasury"),
    # Market makers / Institutional desks
    "0x4f3a120e72c76c22ae802d129f599bfdbc31cb81": ("Wintermute", "market_maker"),
    "0xdbf5e9c5206d0db70a90108bf936da60221dc080": ("Wintermute 2", "market_maker"),
    "0x9b64203878f24eb0cdf55c8c6fa7d0ecba0ed771": ("Jump Trading", "market_maker"),
    "0xf584f8728b874a6a5c7a8d4d387c9aae9172d621": ("Jump Trading 2", "market_maker"),
    # Staking / Bridges
    "0x00000000219ab540356cbb839cbe05303d7705fa": ("ETH2 Beacon Deposit", "staking"),
    "0xae7ab96520de3a18e5e111b5eaab095312d7fe84": ("Lido stETH", "staking"),
}

EXCHANGE_KEYWORDS = (
    "binance",
    "coinbase",
    "okx",
    "okex",
    "bybit",
    "kraken",
    "bitfinex",
    "huobi",
    "htx",
    "kucoin",
    "gate.io",
    "bitget",
    "mexc",
    "upbit",
    "bithumb",
    "gemini",
    "crypto.com",
    "deribit",
)

MARKET_MAKER_KEYWORDS = ("wintermute", "jump trading", "cumberland", "amber", "b2c2", "dwf")
TREASURY_KEYWORDS = ("treasury", "mint", "burn", "issuer", "tether", "circle")
STAKING_KEYWORDS = ("staking", "beacon", "lido", "eigen", "rocket pool", "vault")


@dataclass(frozen=True)
class EntityInfo:
    label: str
    category: str  # exchange | market_maker | treasury | staking | unknown


def classify_entity(address: Optional[str] = None, owner_name: Optional[str] = None) -> EntityInfo:
    """Resolve an entity's readable label and category from address or owner text."""
    addr = (address or "").strip().lower()
    if addr and addr in KNOWN_EVM_LABELS:
        label, cat = KNOWN_EVM_LABELS[addr]
        return EntityInfo(label=label, category=cat)

    name = (owner_name or "").strip()
    low = name.lower()
    if low and low not in ("unknown", "未知", "未知钱包", "none"):
        if any(k in low for k in EXCHANGE_KEYWORDS):
            return EntityInfo(label=name, category="exchange")
        if any(k in low for k in MARKET_MAKER_KEYWORDS):
            return EntityInfo(label=name, category="market_maker")
        if any(k in low for k in TREASURY_KEYWORDS):
            return EntityInfo(label=name, category="treasury")
        if any(k in low for k in STAKING_KEYWORDS):
            return EntityInfo(label=name, category="staking")
        return EntityInfo(label=name, category="unknown")

    short_addr = f"{addr[:6]}...{addr[-4:]}" if len(addr) > 12 else (addr or "未知地址")
    return EntityInfo(label=short_addr, category="unknown")


def classify_flow(
    from_addr: Optional[str] = None,
    to_addr: Optional[str] = None,
    from_owner: Optional[str] = None,
    to_owner: Optional[str] = None,
) -> dict:
    """Classify a transfer into inflow / outflow / internal / transfer + noise flag."""
    src = classify_entity(from_addr, from_owner)
    dst = classify_entity(to_addr, to_owner)

    if src.category == "exchange" and dst.category == "exchange":
        return {
            "direction": "internal",
            "direction_label": "交易所内部划转",
            "from_label": src.label,
            "to_label": dst.label,
            "from_category": src.category,
            "to_category": dst.category,
            "is_noise": True,
            "noise_reason": "exchange_internal",
        }

    if src.category == "market_maker" or dst.category == "market_maker":
        return {
            "direction": "internal",
            "direction_label": "做市商调仓",
            "from_label": src.label,
            "to_label": dst.label,
            "from_category": src.category,
            "to_category": dst.category,
            "is_noise": True,
            "noise_reason": "market_maker",
        }

    if src.category == "exchange" and dst.category != "exchange":
        return {
            "direction": "out",
            "direction_label": "提币流出",
            "from_label": src.label,
            "to_label": dst.label,
            "from_category": src.category,
            "to_category": dst.category,
            "is_noise": False,
            "noise_reason": "",
        }

    if src.category != "exchange" and dst.category == "exchange":
        return {
            "direction": "in",
            "direction_label": "充值流入",
            "from_label": src.label,
            "to_label": dst.label,
            "from_category": src.category,
            "to_category": dst.category,
            "is_noise": False,
            "noise_reason": "",
        }

    is_treasury_or_staking = src.category in ("treasury", "staking") or dst.category in (
        "treasury",
        "staking",
    )
    return {
        "direction": "transfer",
        "direction_label": "国库/质押流转" if is_treasury_or_staking else "链上转账",
        "from_label": src.label,
        "to_label": dst.label,
        "from_category": src.category,
        "to_category": dst.category,
        "is_noise": is_treasury_or_staking,
        "noise_reason": "treasury_or_staking" if is_treasury_or_staking else "",
    }
