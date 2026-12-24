"""4-factor weighted Composite Market Bias verdict engine.

Factors & nominal weights:
  1. Spot whale netflow        35%
  2. Derivatives / funding     25%
  3. Stablecoin liquidity      20%
  4. Institutional / ETF flow  20% (marked unconfigured when no free source is active;
                                    remaining weights are normalized to 100%)

Score range: 0..100 (50 = neutral, >55 bullish/accumulating, <45 bearish/distributing).
Confidence range: 0..100 (derived from data completeness + factor agreement, NEVER equal to score).
"""

from __future__ import annotations

from typing import Optional


def _clamp(val: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, val))


def compute_verdict(
    inflow_usd: float,
    outflow_usd: float,
    btc_funding: Optional[float] = None,
    eth_funding: Optional[float] = None,
    btc_ls_ratio: Optional[float] = None,
    stable_change_pct: Optional[float] = None,
    stable_total_usd: Optional[float] = None,
    fear_greed: Optional[int] = None,
    etf_netflow_usd: Optional[float] = None,
    has_exchange_labels: bool = False,
) -> dict:
    """Compute a normalized weighted verdict and independent confidence metric."""
    net_outflow = float(outflow_usd or 0.0) - float(inflow_usd or 0.0)
    total_labeled_flow = float(outflow_usd or 0.0) + float(inflow_usd or 0.0)

    factors: list[dict] = []

    # 1. Spot Whale Netflow (35%)
    whale_active = has_exchange_labels and total_labeled_flow > 0
    if whale_active:
        ratio = net_outflow / total_labeled_flow
        whale_score = _clamp(50.0 + ratio * 45.0)
        whale_note = (
            f"净流出 ${net_outflow:,.0f} (偏吸筹)"
            if net_outflow > 0
            else f"净流入 ${abs(net_outflow):,.0f} (偏派发)"
            if net_outflow < 0
            else "净流向持平"
        )
    else:
        whale_score = None
        whale_note = "暂无已标注交易所流向数据"

    factors.append(
        {
            "key": "whale_netflow",
            "name": "现货巨鲸净流向",
            "weight_nominal": 0.35,
            "score": round(whale_score, 1) if whale_score is not None else None,
            "available": whale_score is not None,
            "note": whale_note,
        }
    )

    # 2. Derivatives & Funding (25%)
    fund_vals = [f for f in (btc_funding, eth_funding) if f is not None]
    deriv_available = bool(fund_vals) or btc_ls_ratio is not None
    if deriv_available:
        score = 50.0
        parts = []
        if fund_vals:
            avg_funding_pct = (sum(fund_vals) / len(fund_vals)) * 100.0
            score -= avg_funding_pct * 500.0
            parts.append(f"平均费率 {avg_funding_pct:+.4f}%")
        if btc_ls_ratio is not None and btc_ls_ratio > 0:
            score -= (btc_ls_ratio - 1.15) * 18.0
            parts.append(f"多空比 {btc_ls_ratio:.2f}")
        deriv_score = _clamp(score)
        deriv_note = " / ".join(parts)
    else:
        deriv_score = None
        deriv_note = "衍生品数据暂不可用"

    factors.append(
        {
            "key": "derivatives",
            "name": "衍生品拥挤与费率",
            "weight_nominal": 0.25,
            "score": round(deriv_score, 1) if deriv_score is not None else None,
            "available": deriv_score is not None,
            "note": deriv_note,
        }
    )

    # 3. Stablecoin Liquidity (20%)
    if stable_change_pct is not None:
        stable_score = _clamp(50.0 + stable_change_pct * 15.0)
        stable_note = f"稳定币变化 {stable_change_pct:+.2f}%"
    elif stable_total_usd is not None and stable_total_usd > 0:
        stable_score = 50.0
        stable_note = f"总量 ${stable_total_usd / 1e9:.1f}B（缺少变化率，暂按中性）"
    else:
        stable_score = None
        stable_note = "稳定币数据暂不可用"

    factors.append(
        {
            "key": "stablecoin",
            "name": "稳定币弹药库",
            "weight_nominal": 0.20,
            "score": round(stable_score, 1) if stable_score is not None else None,
            "available": stable_score is not None,
            "note": stable_note,
        }
    )

    # 4. Institutional / ETF Flows (20%)
    if etf_netflow_usd is not None:
        etf_score = _clamp(50.0 + (etf_netflow_usd / 3e8) * 35.0)
        etf_note = f"ETF 净流向 ${etf_netflow_usd / 1e6:+.1f}M"
    else:
        etf_score = None
        etf_note = "未接入（无稳定免费数据源，已自动归一化其余权重）"

    factors.append(
        {
            "key": "etf",
            "name": "机构 / ETF 资金流",
            "weight_nominal": 0.20,
            "score": round(etf_score, 1) if etf_score is not None else None,
            "available": etf_score is not None,
            "note": etf_note,
        }
    )

    avail = [f for f in factors if f["available"]]
    total_w = sum(f["weight_nominal"] for f in avail)
    if total_w > 0:
        for f in factors:
            f["weight_effective"] = round(f["weight_nominal"] / total_w, 4) if f["available"] else 0.0
        final_score = sum(f["score"] * f["weight_effective"] for f in avail)
    else:
        for f in factors:
            f["weight_effective"] = 0.0
        final_score = 50.0

    if fear_greed is not None:
        fng_label = (
            "极度恐惧" if fear_greed < 25 else "恐惧" if fear_greed < 45 else "中性" if fear_greed < 56 else "贪婪" if fear_greed < 75 else "极度贪婪"
        )
    else:
        fng_label = None

    final_score_rounded = int(round(_clamp(final_score)))

    coverage = total_w
    if len(avail) >= 2:
        mean_s = sum(f["score"] for f in avail) / len(avail)
        variance = sum((f["score"] - mean_s) ** 2 for f in avail) / len(avail)
        std = variance ** 0.5
        agreement = _clamp(1.0 - std / 35.0, 0.0, 1.0)
    elif len(avail) == 1:
        agreement = 0.5
    else:
        agreement = 0.0

    confidence = int(round(_clamp((coverage * 0.6 + agreement * 0.4) * 100.0)))

    if final_score_rounded >= 70:
        label, bias = "强力吸筹", "bullish"
    elif final_score_rounded >= 56:
        label, bias = "偏多吸筹", "bullish"
    elif final_score_rounded <= 30:
        label, bias = "强力派发", "bearish"
    elif final_score_rounded <= 44:
        label, bias = "偏空派发", "bearish"
    else:
        label, bias = "中性震荡", "neutral"

    return {
        "score": final_score_rounded,
        "confidence": confidence,
        "label": label,
        "bias": bias,
        "coverage_pct": int(round(coverage * 100)),
        "net_outflow_usd": round(net_outflow, 2),
        "inflow_usd": round(float(inflow_usd or 0.0), 2),
        "outflow_usd": round(float(outflow_usd or 0.0), 2),
        "has_exchange_labels": whale_active,
        "fear_greed_label": fng_label,
        "factors": factors,
        "summary": (
            f"综合研判 {final_score_rounded}/100（{label}，置信度 {confidence}%，"
            f"数据覆盖 {int(round(coverage * 100))}%）。"
        ),
    }
