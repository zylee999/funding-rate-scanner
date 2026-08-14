"""Configuration dataclasses and shared paths for the daytrade engine."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

SCANNER_URL = "http://localhost:8080/api/latest"
SCAN_FALLBACK = REPO_ROOT / "scan_result.json"
HISTORY_DB = REPO_ROOT / "funding_history.db"
DAYTRADE_DB = REPO_ROOT / "daytrade_state.db"


@dataclass(frozen=True)
class SessionConfig:
    settlement_hours_utc: tuple[int, ...] = (0, 8, 16)
    or_minutes: int = 30
    exit_lead_minutes: int = 15


@dataclass(frozen=True)
class TradingConfig:
    max_positions: int = 4
    min_score: float = 45.0
    max_chg_24h: float = 80.0
    min_mc: float = 500_000.0
    max_ls: float = 6.0
    bluechip_vol: float = 100_000_000.0
    bluechip_ls: float = 4.0
    bluechip_funding: float = 0.003
    fr_extreme: float = 0.005
    oi_mc_extreme: float = 2.0
    oi_divergence: float = -0.05
    adx_min: float = 20.0
    atr_period: int = 14
    ema_period: int = 50
    sl_atr_mult: float = 2.0
    sl_min: float = 0.05
    tp_atr_mult: float = 4.0
    tp_min: float = 0.08
    entry_bps: float = 10.0
    er_trend_min: float = 0.6
    er_noise_max: float = 0.3


@dataclass(frozen=True)
class CostConfig:
    taker_fee: float = 0.0005
    maker_fee: float = 0.0002
    slippage_min: float = 0.0005
    slippage_vol_mult: float = 0.1
    use_funding_cost: bool = True


@dataclass(frozen=True)
class WatchlistConfig:
    symbols: tuple[str, ...] = (
        "BTCUSDT",
        "ETHUSDT",
        "BNBUSDT",
        "SOLUSDT",
        "XRPUSDT",
        "DOGEUSDT",
        "ADAUSDT",
        "AVAXUSDT",
        "LINKUSDT",
        "SUIUSDT",
    )
    top_n: int = 20
