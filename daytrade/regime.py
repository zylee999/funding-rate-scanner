"""Scanner-signal direction gate and qualification filters."""
from __future__ import annotations

from dataclasses import dataclass

from .config import TradingConfig, SCANNER_URL, SCAN_FALLBACK


@dataclass(frozen=True)
class DirectionPolicy:
    long_ok: bool
    short_ok: bool
    fade_long: bool
    fade_short: bool


POLICY = {
    "A": DirectionPolicy(long_ok=True, short_ok=False, fade_long=False, fade_short=False),
    "B": DirectionPolicy(long_ok=False, short_ok=True, fade_long=False, fade_short=False),
    "C": DirectionPolicy(long_ok=False, short_ok=True, fade_long=False, fade_short=True),
    "D": DirectionPolicy(long_ok=True, short_ok=False, fade_long=True, fade_short=False),
    "N": DirectionPolicy(long_ok=True, short_ok=True, fade_long=False, fade_short=False),
}


def policy_for(state: str | None) -> DirectionPolicy:
    return POLICY.get(state or "N", POLICY["N"])


def _num(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def load_rows(url: str = SCANNER_URL, fallback: str | None = None) -> list[dict]:
    import json
    from pathlib import Path

    import requests

    rows: list[dict] = []
    try:
        payload = requests.get(url, timeout=10).json()
        if isinstance(payload, list):
            rows = payload
        elif isinstance(payload, dict) and isinstance(payload.get("data"), list):
            rows = payload["data"]
    except Exception:
        rows = []

    if not rows and fallback and Path(fallback).exists():
        try:
            loaded = json.loads(Path(fallback).read_text())
            rows = loaded if isinstance(loaded, list) else loaded.get("data", [])
        except Exception:
            rows = []
    return rows


def get_row(rows: list[dict], symbol: str) -> dict | None:
    for row in rows:
        if row.get("symbol") == symbol:
            return row
    return None


def is_fr_extreme(row: dict, cfg: TradingConfig) -> bool:
    return abs(_num(row.get("funding_rate"))) >= cfg.fr_extreme


def is_oi_extreme(row: dict, cfg: TradingConfig) -> bool:
    return _num(row.get("oi_mc_ratio")) >= cfg.oi_mc_extreme


def qualify(row: dict | None, cfg: TradingConfig) -> tuple[bool, list[str]]:
    if row is None:
        return False, ["no scanner row"]

    reasons: list[str] = []
    score = _num(row.get("score"))
    funding = _num(row.get("funding_rate"))
    chg24 = _num(row.get("price_change_pct"))
    mc = _num(row.get("market_cap"))
    volume = _num(row.get("volume_24h"))
    ls = _num(row.get("ls_ratio"))
    oi_delta = row.get("oi_delta")

    bluechip = (
        volume >= cfg.bluechip_vol
        and 0 < ls < cfg.bluechip_ls
        and abs(funding) <= cfg.bluechip_funding
    )
    if score < cfg.min_score and not bluechip:
        reasons.append("score below gate")

    if abs(chg24) > cfg.max_chg_24h:
        reasons.append("24h extreme move")

    if mc <= 0 or mc < cfg.min_mc:
        reasons.append("market cap below gate")

    if ls <= 0 or ls > cfg.max_ls:
        reasons.append("LS unknown or too crowded")

    if oi_delta is not None and _num(oi_delta) < cfg.oi_divergence and chg24 > 0:
        reasons.append("OI divergence")

    return (len(reasons) == 0, reasons)
