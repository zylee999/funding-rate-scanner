"""TradingView Screener second-layer filter for trend candidates.

This module is intentionally optional. If the `tvscreener` package is not
installed or TradingView is unreachable, the filter fails open so the main
autotrade loop keeps working.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("tv_filter")


@dataclass(frozen=True)
class TVFilterConfig:
    rsi_max: float = 70.0
    adx_min: float = 20.0
    perf_1m_min: float = 0.0


def to_tv_symbol(binance_symbol: str) -> str:
    """Map a Binance USDT perpetual symbol to a TradingView crypto symbol."""
    return f"BINANCE:{binance_symbol}"


def _number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
        return number
    except (TypeError, ValueError):
        return None


def evaluate_tv_row(
    symbol: str,
    row: dict[str, Any],
    cfg: TVFilterConfig | None = None,
) -> tuple[bool, list[str]]:
    """Decide whether a TradingView row confirms the trend candidate."""
    cfg = cfg or TVFilterConfig()
    reasons: list[str] = []

    rsi = _number(row.get("RSI") or row.get("rsi"))
    adx = _number(row.get("ADX") or row.get("adx"))
    perf_1m = _number(row.get("Perf.1M") or row.get("perf_1m"))

    if rsi is not None and rsi > cfg.rsi_max:
        reasons.append(f"RSI overbought ({rsi:.1f})")
    if adx is not None and adx < cfg.adx_min:
        reasons.append(f"ADX weak ({adx:.1f})")
    if perf_1m is not None and perf_1m < cfg.perf_1m_min:
        reasons.append(f"1M performance negative ({perf_1m:.1f}%)")

    return len(reasons) == 0, reasons


def fetch_tv_rows(symbols: list[str]) -> dict[str, dict[str, Any]]:
    """Fetch selected TradingView columns for the supplied crypto symbols.

    Returns an empty map on any failure so callers can fail open.
    """
    try:
        from tvscreener import Screener  # type: ignore
    except Exception as exc:
        logger.warning("tvscreener not installed, skipping trend filter: %s", exc)
        return {}

    try:
        screener = Screener()
        screener.crypto.select(
            "name",
            "RSI",
            "ADX",
            "Perf.1M",
        )
        tv_symbols = [to_tv_symbol(s) for s in symbols]
        screener.crypto.where(lambda df: df["name"].isin(tv_symbols))
        df = screener.crypto.get()
    except Exception as exc:
        logger.warning("TradingView trend filter failed open: %s", exc)
        return {}

    rows: dict[str, dict[str, Any]] = {}
    try:
        for record in df.to_dict(orient="records"):
            name = record.get("name")
            if name:
                rows[str(name)] = record
    except Exception:
        return {}
    return rows


def apply_trend_filter(
    candidates: list[dict],
    cfg: TVFilterConfig | None = None,
) -> list[dict]:
    """Apply the TV filter only to trend-mode candidates.

    Funding-mode candidates are returned unchanged. If TradingView is
    unavailable, trend candidates also pass through with `tv_status=skipped`.
    """
    cfg = cfg or TVFilterConfig()
    trend_candidates = [c for c in candidates if c.get("mode") == "trend"]
    if not trend_candidates:
        return candidates

    symbols = [c["symbol"] for c in trend_candidates]
    tv_rows = fetch_tv_rows(symbols)
    if not tv_rows:
        for candidate in trend_candidates:
            candidate["tv_status"] = "skipped"
            candidate["tv_reason"] = "tvscreener unavailable"
        return candidates

    filtered = []
    for candidate in candidates:
        if candidate.get("mode") != "trend":
            filtered.append(candidate)
            continue
        symbol = candidate["symbol"]
        tv_symbol = to_tv_symbol(symbol)
        row = tv_rows.get(tv_symbol) or tv_rows.get(symbol)
        if row is None:
            candidate["tv_status"] = "no_data"
            candidate["tv_reason"] = "no TradingView row"
            continue
        ok, reasons = evaluate_tv_row(symbol, row, cfg)
        if ok:
            candidate["tv_status"] = "pass"
            candidate["tv_reason"] = ""
            filtered.append(candidate)
        else:
            candidate["tv_status"] = "reject"
            candidate["tv_reason"] = ", ".join(reasons)
    return filtered
