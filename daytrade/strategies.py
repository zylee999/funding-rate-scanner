"""Intraday signal generation: ORB breakout, ORB fade, and Taylor rhythm."""
from __future__ import annotations

from dataclasses import dataclass, field

from .bars import Bar
from .config import TradingConfig
from .regime import DirectionPolicy


@dataclass(frozen=True)
class Signal:
    symbol: str
    side: str
    kind: str
    entry: float
    stop: float
    target: float
    ts: int
    meta: dict = field(default_factory=dict)


def _bps(cfg: TradingConfig) -> float:
    return cfg.entry_bps / 10000.0


def _stop_pct(cfg: TradingConfig, ind: dict) -> float:
    return max(cfg.sl_atr_mult * ind["atr_pct"], cfg.sl_min)


def _target_pct(cfg: TradingConfig, ind: dict) -> float:
    return max(cfg.tp_atr_mult * ind["atr_pct"], cfg.tp_min)


def orb_breakout(
    symbol: str,
    or_high: float,
    or_low: float,
    last_close: float,
    policy: DirectionPolicy,
    cfg: TradingConfig,
    ind: dict,
    ts: int,
) -> Signal | None:
    bps = _bps(cfg)
    sl = _stop_pct(cfg, ind)
    tp = _target_pct(cfg, ind)
    trend_ok = ind["adx"] >= cfg.adx_min and ind.get("er", 0) >= cfg.er_trend_min

    if (
        policy.long_ok
        and trend_ok
        and last_close > ind["ema"]
        and last_close > or_high * (1 + bps)
    ):
        entry = or_high * (1 + bps)
        return Signal(
            symbol, "long", "orb_breakout", entry, entry * (1 - sl), entry * (1 + tp),
            ts, {"or_high": or_high, "or_low": or_low},
        )
    if (
        policy.short_ok
        and trend_ok
        and last_close < ind["ema"]
        and last_close < or_low * (1 - bps)
    ):
        entry = or_low * (1 - bps)
        return Signal(
            symbol, "short", "orb_breakout", entry, entry * (1 + sl), entry * (1 - tp),
            ts, {"or_high": or_high, "or_low": or_low},
        )
    return None


def orb_fade(
    symbol: str,
    or_high: float,
    or_low: float,
    last_close: float,
    policy: DirectionPolicy,
    cfg: TradingConfig,
    ind: dict,
    ts: int,
) -> Signal | None:
    bps = _bps(cfg)
    sl = _stop_pct(cfg, ind)

    noise_ok = ind.get("er", 0) <= cfg.er_noise_max

    if policy.fade_long and noise_ok and last_close < or_low * (1 - bps):
        entry = or_low * (1 - bps)
        return Signal(
            symbol, "long", "orb_fade", entry, entry * (1 - sl), or_high,
            ts, {"or_high": or_high, "or_low": or_low},
        )
    if policy.fade_short and noise_ok and last_close > or_high * (1 + bps):
        entry = or_high * (1 + bps)
        return Signal(
            symbol, "short", "orb_fade", entry, entry * (1 + sl), or_low,
            ts, {"or_high": or_high, "or_low": or_low},
        )
    return None


def taylor(
    symbol: str,
    prior_open: float,
    prior_high: float,
    prior_low: float,
    prior_close: float,
    current_open: float,
    current_low: float,
    current_high: float,
    policy: DirectionPolicy,
    cfg: TradingConfig,
    ind: dict,
    ts: int,
) -> Signal | None:
    bps = _bps(cfg)
    sl = _stop_pct(cfg, ind)
    trend_ok = ind["adx"] >= cfg.adx_min and ind.get("er", 0) >= cfg.er_trend_min
    lower_open = current_open < prior_close * (1 - 0.0005)
    higher_open = current_open > prior_close * (1 + 0.0005)

    if (
        trend_ok
        and policy.long_ok
        and prior_close > prior_open
        and lower_open
        and current_low <= prior_low * (1 + 0.0002)
    ):
        entry = prior_low * (1 + bps)
        return Signal(
            symbol, "long", "taylor", entry, entry * (1 - sl), prior_high,
            ts, {"prior_high": prior_high, "prior_low": prior_low},
    )
    if (
        trend_ok
        and policy.short_ok
        and prior_close < prior_open
        and higher_open
        and current_high >= prior_high * (1 - 0.0002)
    ):
        entry = prior_high * (1 - bps)
        return Signal(
            symbol, "short", "taylor", entry, entry * (1 + sl), prior_low,
            ts, {"prior_high": prior_high, "prior_low": prior_low},
        )
    return None


def _session_stats(bars: list[Bar]) -> dict:
    if not bars:
        return {}
    return {
        "open": bars[0].open,
        "high": max(b.high for b in bars),
        "low": min(b.low for b in bars),
        "close": bars[-1].close,
    }


def evaluate(
    symbol: str,
    state: str,
    or_bars: list[Bar],
    bars: list[Bar],
    prior_bars: list[Bar],
    policy: DirectionPolicy,
    cfg: TradingConfig,
    ind: dict,
    ts: int,
) -> Signal | None:
    if not or_bars or not bars:
        return None
    or_high = max(b.high for b in or_bars)
    or_low = min(b.low for b in or_bars)
    last_close = bars[-1].close

    if state in ("C", "D"):
        sig = orb_fade(symbol, or_high, or_low, last_close, policy, cfg, ind, ts)
        if sig:
            return sig

    sig = orb_breakout(symbol, or_high, or_low, last_close, policy, cfg, ind, ts)
    if sig:
        return sig

    prior = _session_stats(prior_bars)
    current = _session_stats(bars)
    if prior and current:
        sig = taylor(
            symbol,
            prior["open"], prior["high"], prior["low"], prior["close"],
            current["open"], current["low"], current["high"],
            policy, cfg, ind, ts,
        )
        if sig:
            return sig
    return None
