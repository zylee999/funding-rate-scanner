#!/usr/bin/env python3
"""
Shared scoring module for funding rate scanner.
Both sync and async workers use the same formula.
"""
import sys
from typing import Optional


def calculate_score(
    funding_rate: float,
    oi_mc_ratio: float,
    ls_ratio: float,
    countdown_sec: int,
    volume_24h: float,
    max_volume: float,
    oi_delta: float = 0.0,
    depth_bid: float = 0.0,
    depth_ask: float = 0.0,
    target_size: float = 10000.0,
    volatility_1h: float = 0.0,
) -> float:
    """
    Composite score (0-100) with v3 enhancements:

    Sub-scores:
      funding_score (40%): absolute funding rate magnitude
      oi_score      (20%): OI/MC ratio (crowding risk)
      volume_score  (20%): relative 24h volume
      ls_score      (20%): long/short imbalance

    Multipliers (applied after weighted sum):
      Depth penalty:  Φ(Depth) = min((bid+ask)_0.5% / target_size × 10, 1.0)
                      Reduces score if order book too thin for position size.
      Volatility penalty: Ψ(σ) = exp(-λ × σ_1h)
                      Reduces score during high volatility.
      Settlement urgency: boosts score as settlement approaches.

    References:
      Section 三 of the system upgrade proposal.
    """
    # ── Sub-scores ──────────────────────────────────────────
    funding_score = min(abs(funding_rate) * 120, 1.0)
    oi_score = min(oi_mc_ratio / 3, 1.0) if oi_mc_ratio > 0 else 0.0
    vol_score = min(volume_24h / max(max_volume, 1) * 8, 0.5)
    
    ls_score = 0.0
    if ls_ratio > 0:
        ls_score = min(abs(ls_ratio - 1) * 0.15, 0.3)

    # Weighted base score
    base_score = (
        funding_score * 0.40
        + oi_score * 0.20
        + vol_score * 0.20
        + ls_score * 0.20
    )

    # ── Depth penalty Φ(Depth) ───────────────────────────────
    # If the 0.5% depth can't cover 10x the target position, penalize
    depth_factor = 1.0
    if depth_bid > 0 and depth_ask > 0:
        total_depth = depth_bid + depth_ask
        depth_factor = min(total_depth / (target_size * 10), 1.0)
        depth_factor = max(depth_factor, 0.1)  # floor at 10%

    # ── Volatility penalty Ψ(σ) ──────────────────────────────
    # λ = 1.5 sensitivity; σ_1h as decimal (0.05 = 5%)
    vol_factor = 1.0
    if volatility_1h > 0:
        import math
        lambda_sens = 1.5
        vol_factor = math.exp(-lambda_sens * volatility_1h)
        vol_factor = max(vol_factor, 0.15)  # floor at 15%

    # ── Settlement urgency boost ──────────────────────────────
    time_boost = 1.0
    if countdown_sec > 0:
        # Linear: 0% at 8h, up to 30% boost at 0h
        proximity = max(0.0, 1.0 - countdown_sec / 28800)
        time_boost = 1.0 + proximity * 0.30

    # ── OI delta adjustment ──────────────────────────────────
    delta_adj = 1.0
    if oi_delta != 0:
        # Positive OI delta + extreme funding = squeeze potential, boost slightly
        # Negative OI delta = unwinding, reduce
        if funding_rate > 0 and oi_delta > 0:
            delta_adj = 1.0 + min(abs(oi_delta) * 2, 0.10)
        elif funding_rate < 0 and oi_delta < 0:
            delta_adj = 1.0 + min(abs(oi_delta) * 2, 0.10)
        else:
            delta_adj = 1.0 - min(abs(oi_delta), 0.05)

    # ── Final score ──────────────────────────────────────────
    score = base_score * depth_factor * vol_factor * time_boost * delta_adj * 100

    return round(min(score, 100.0), 1)


def get_oi_deltas(symbols: list[str] = None) -> dict[str, float]:
    """Get OI changes from history, return {symbol: delta}."""
    try:
        import history
        return history.get_oi_changes(symbols)
    except Exception as e:
        print(f"  OI delta lookup failed (non-fatal): {e}", file=sys.stderr)
        return {}
