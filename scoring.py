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
) -> float:
    """
    Composite score (0-100) with weighted components:
    
    - funding_score (45%): absolute funding rate magnitude
    - oi_score (20%): OI/MC ratio (crowding risk)
    - volume_score (10%): relative 24h volume
    - ls_score (10%): long/short imbalance
    - time_score (10%): proximity to next funding settlement
    - delta_score (5%): OI change direction/magnitude (new)

    Higher is more actionable for arbitrage/positioning.
    """
    # 1. Funding rate (0-1)
    funding_score = min(abs(funding_rate) * 120, 1.0)

    # 2. OI/MC ratio (0-1)
    oi_score = min(oi_mc_ratio / 3, 1.0)

    # 3. Volume (0-0.5)
    vol_score = min(volume_24h / max(max_volume, 1) * 8, 0.5)

    # 4. Long/Short imbalance (0-0.3)
    ls_score = 0.0
    if ls_ratio > 0:
        ls_score = min(abs(ls_ratio - 1) * 0.15, 0.3)

    # 5. Settlement urgency (0-1): closer to settlement = higher weight
    # 8 hours = 28800 seconds between settlements
    time_score = 0.0
    if countdown_sec > 0:
        time_score = max(0.0, 1.0 - countdown_sec / 28800)
        # Boost if < 1 hour remaining
        if countdown_sec < 3600:
            time_score *= 1.5

    # 6. OI delta (0-0.2): OI change matters
    delta_score = 0.0
    if oi_delta != 0:
        delta_score = min(abs(oi_delta) * 2, 0.2)

    # Weighted sum
    score = (
        funding_score * 0.45
        + oi_score * 0.20
        + vol_score * 0.10
        + ls_score * 0.10
        + time_score * 0.10
        + delta_score * 0.05
    ) * 100

    return round(score, 1)


def get_oi_deltas(symbols: list[str] = None) -> dict[str, float]:
    """Get OI changes from history, return {symbol: delta}."""
    try:
        import history
        return history.get_oi_changes(symbols)
    except Exception as e:
        print(f"  OI delta lookup failed (non-fatal): {e}", file=sys.stderr)
        return {}
