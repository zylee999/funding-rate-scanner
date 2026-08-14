"""Technical indicators used by the daytrade strategies."""
from __future__ import annotations

from .bars import Bar
from .config import TradingConfig


def ema(values: list[float], period: int) -> float:
    if not values:
        return 0.0
    if len(values) < period:
        return sum(values) / len(values)
    k = 2.0 / (period + 1)
    value = sum(values[:period]) / period
    for v in values[period:]:
        value = v * k + value * (1 - k)
    return value


def true_ranges(bars: list[Bar]) -> list[float]:
    trs = []
    for i in range(1, len(bars)):
        h = bars[i].high
        low = bars[i].low
        pc = bars[i - 1].close
        trs.append(max(h - low, abs(h - pc), abs(low - pc)))
    return trs


def atr(bars: list[Bar], period: int = 14) -> float:
    trs = true_ranges(bars)
    if not trs:
        return 0.0
    recent = trs[-period:]
    return sum(recent) / len(recent)


def atr_pct(bars: list[Bar], period: int = 14) -> float:
    a = atr(bars, period)
    last = bars[-1].close if bars else 0.0
    return a / last if last > 0 else 0.0


def adx(bars: list[Bar], period: int = 14) -> float:
    n = len(bars)
    if n < period * 2 + 1:
        return 0.0

    trs: list[float] = []
    pdms: list[float] = []
    ndms: list[float] = []
    for i in range(1, n):
        up = bars[i].high - bars[i - 1].high
        down = bars[i - 1].low - bars[i].low
        plus = up if (up > down and up > 0) else 0.0
        minus = down if (down > up and down > 0) else 0.0
        tr = max(
            bars[i].high - bars[i].low,
            abs(bars[i].high - bars[i - 1].close),
            abs(bars[i].low - bars[i - 1].close),
        )
        trs.append(tr)
        pdms.append(plus)
        ndms.append(minus)

    atr_val = sum(trs[:period]) / period
    pdi = sum(pdms[:period]) / period
    ndi = sum(ndms[:period]) / period

    def _dx(p: float, nd: float) -> float:
        total = p + nd
        return 100.0 * abs(p - nd) / total if total > 0 else 0.0

    adx_val = _dx(pdi, ndi)
    for i in range(period, len(trs)):
        atr_val = (atr_val * (period - 1) + trs[i]) / period
        pdi = (pdi * (period - 1) + pdms[i]) / period
        ndi = (ndi * (period - 1) + ndms[i]) / period
        adx_val = (adx_val * (period - 1) + _dx(pdi, ndi)) / period
    return adx_val


def efficiency_ratio(bars: list[Bar], period: int = 14) -> float:
    if len(bars) < period + 1:
        return 0.0
    closes = [b.close for b in bars][-(period + 1):]
    net = abs(closes[-1] - closes[0])
    total = sum(abs(closes[i] - closes[i - 1]) for i in range(1, len(closes)))
    return net / total if total > 0 else 0.0


def compute(bars: list[Bar], cfg: TradingConfig) -> dict:
    closes = [b.close for b in bars]
    return {
        "atr": atr(bars, cfg.atr_period),
        "atr_pct": atr_pct(bars, cfg.atr_period),
        "adx": adx(bars, cfg.atr_period),
        "ema": ema(closes, cfg.ema_period),
        "er": efficiency_ratio(bars, cfg.atr_period),
        "last_close": closes[-1] if closes else 0.0,
    }
