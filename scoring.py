#!/usr/bin/env python3
"""
Shared scoring module v5 — DBS directional bias scoring.

Replaces the naive |funding_rate| scoring with a directional bias score
that distinguishes strong momentum (dangerous to fade) from momentum
exhaustion (high-probability funding arbitrage).

DBS ∈ [-1, 1]
  +1 = extremely bullish (never short)
  -1 = extremely bearish (never long)
  |DBS| < 0.3 = neutral regime where funding arbitrage is valid
"""
import math
import sys


MAX_VOLUME_TO_MC_RATIO = 20.0
MAX_OI_MC_RATIO = 10.0


def _sigmoid(x: float) -> float:
    """Numerically stable sigmoid; avoids math.exp overflow for large |x|."""
    if x >= 0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


def validate_market_data(
    market_cap: float,
    volume_24h: float,
    oi_mc_ratio: float,
) -> tuple[bool, str]:
    """Return (valid, reason)."""
    if market_cap <= 0:
        return False, "missing market cap"
    if volume_24h > market_cap * MAX_VOLUME_TO_MC_RATIO:
        return False, "market cap inconsistent with 24h volume"
    if oi_mc_ratio > MAX_OI_MC_RATIO:
        return False, "oi/mc ratio out of range"
    return True, ""


def calculate_dbs(
    funding_rate: float,
    oi_zscore: float = 0.0,
    lsr_deviation: float = 0.0,
) -> float:
    """
    Directional Bias Score.

    DBS = 0.5·tanh(F/0.001) + 0.3·sign(F)·(sigmoid(ΔOI)-0.5) - 0.2·tanh(ΔLSR)

    The OI term is centered so dOI == 0 contributes exactly 0 instead of the
    old ±0.15 cold-start bias.
    """
    F = funding_rate
    dOI = oi_zscore
    dLSR = lsr_deviation

    term1 = 0.5 * math.tanh(F / 0.001) if F != 0 else 0.0
    if dOI == 0:
        term2 = 0.0
    else:
        sigmoid_oi = _sigmoid(dOI)
        term2 = 0.3 * (1.0 if F >= 0 else -1.0) * (sigmoid_oi - 0.5)
    term3 = -0.2 * math.tanh(dLSR)

    dbs = term1 + term2 + term3
    return round(max(-1.0, min(1.0, dbs)), 4)


def classify_market_state(
    funding_rate: float,
    oi_zscore: float = 0.0,
    lsr_deviation: float = 0.0,
) -> str:
    """
    Classify market microstructure into A/B/C/D/neutral.

    A: strong long drive  — F >> 0, ΔOI > 1.5, ΔLSR < -1  → forbid short
    B: short hedging      — F << 0, ΔOI > 1.5, ΔLSR > 1   → forbid long
    C: long exhaustion    — F >> 0, ΔOI < 0, ΔLSR > 0.5   → high-prob short arbitrage
    D: short exhaustion   — F << 0, ΔOI < 0, ΔLSR < -0.5  → high-prob long arbitrage
    """
    F = funding_rate
    dOI = oi_zscore
    dLSR = lsr_deviation

    if F > 0.0005 and dOI > 1.5 and dLSR < -1.0:
        return "A"
    if F < -0.0005 and dOI > 1.5 and dLSR > 1.0:
        return "B"
    if F > 0.0005 and dOI < 0 and dLSR > 0.5:
        return "C"
    if F < -0.0005 and dOI < 0 and dLSR < -0.5:
        return "D"
    return "N"


def _state_penalty(state: str, funding_rate: float) -> float:
    """Multiplier on arbitrage score based on market state."""
    if state == "A":
        return 0.15 if funding_rate > 0 else 0.7
    if state == "B":
        return 0.15 if funding_rate < 0 else 0.7
    if state == "C":
        return 1.15 if funding_rate > 0 else 0.8
    if state == "D":
        return 1.15 if funding_rate < 0 else 0.8
    return 1.0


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
    oi_zscore: float = 0.0,
    lsr_deviation: float = 0.0,
) -> tuple[float, str, float]:
    """
    Composite score with DBS state gating.

    Returns (score, market_state, dbs_value).
    score ∈ [0, 100]; state ∈ {A,B,C,D,N}; dbs ∈ [-1,1].
    """
    dbs = calculate_dbs(funding_rate, oi_zscore, lsr_deviation)
    state = classify_market_state(funding_rate, oi_zscore, lsr_deviation)

    # ── Sub-scores (each normalized to [0, 1]) ──────────────
    funding_score = min(abs(funding_rate) * 120, 1.0)
    oi_score = min(oi_mc_ratio / 3, 1.0) if oi_mc_ratio > 0 else 0.0
    vol_score = min(volume_24h / max(max_volume, 1) * 8, 1.0)

    ls_score = 0.0
    if ls_ratio and ls_ratio > 0:
        if funding_rate > 0:
            # Positive funding + long crowding = fading longs pays well.
            ls_score = min(max((ls_ratio - 1.0) * 0.5, 0.0), 1.0)
        elif funding_rate < 0:
            # Negative funding + short crowding = fading shorts pays well.
            ls_score = min(max((1.0 - ls_ratio) * 0.5, 0.0), 1.0)

    base_score = (
        funding_score * 0.40
        + oi_score * 0.20
        + vol_score * 0.20
        + ls_score * 0.20
    )

    # ── Depth penalty Φ(Depth) ──────────────────────────────
    depth_factor = 1.0
    if depth_bid > 0 and depth_ask > 0:
        total_depth = depth_bid + depth_ask
        depth_factor = min(total_depth / (target_size * 10), 1.0)
        depth_factor = max(depth_factor, 0.1)

    # ── Volatility penalty Ψ(σ) ─────────────────────────────
    vol_factor = 1.0
    if volatility_1h > 0:
        vol_factor = math.exp(-1.5 * volatility_1h)
        vol_factor = max(vol_factor, 0.15)

    # ── Settlement urgency ──────────────────────────────────
    time_boost = 1.0
    if countdown_sec > 0:
        if countdown_sec < 1800:
            # Last 30 minutes before settlement: squeeze/fade risk is highest.
            time_boost = 0.6
        else:
            proximity = max(0.0, 1.0 - countdown_sec / 28800)
            time_boost = 1.0 + proximity * 0.30

    # ── OI delta adjustment (exhaustion, not momentum) ──────
    delta_adj = 1.0
    if oi_delta != 0:
        same_dir = (
            (funding_rate > 0 and oi_delta > 0)
            or (funding_rate < 0 and oi_delta < 0)
        )
        if same_dir:
            delta_adj = 1.0 - min(abs(oi_delta) * 2, 0.10)
        else:
            delta_adj = 1.0 + min(abs(oi_delta) * 3, 0.15)

    # ── DBS regime gate ─────────────────────────────────────
    dbs_factor = 1.0
    if abs(dbs) > 0.6:
        dbs_factor = 0.25
    elif abs(dbs) > 0.3:
        dbs_factor = 0.5

    state_penalty = _state_penalty(state, funding_rate)

    score = (
        base_score
        * depth_factor
        * vol_factor
        * time_boost
        * delta_adj
        * dbs_factor
        * state_penalty
        * 100
    )

    return round(min(score, 100.0), 1), state, dbs


def get_oi_deltas(symbols: list[str] = None) -> dict[str, float]:
    """Get OI changes from history, return {symbol: delta}."""
    try:
        import history
        return history.get_oi_changes(symbols)
    except Exception as e:
        print(f"  OI delta lookup failed (non-fatal): {e}", file=sys.stderr)
        return {}
