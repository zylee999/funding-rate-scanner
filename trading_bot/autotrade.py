#!/usr/bin/env python3
"""
trading_bot/autotrade.py  — long-only funding scanner execution bot

Rule set:
  - long only, max 4 concurrent positions
  - no daily open-count limit; same symbol can only be opened once per day
  - hard gates: score>=45 or bluechip exemption, |24h change|<=80%,
    MC>=500k, no OI divergence, LS known and <=6, ADX14>=20, price>EMA50(1h)
  - five signal tiers -> three sizing tiers (STRONG/MODERATE/WEAK)
  - SL = max(2*ATR14, 5%), TP = max(4*ATR14, 8%)
  - exchange-side SL/TP algo orders with -4130 residual cancel/re-place
"""

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import ccxt
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tv_filter

if __package__:
    from . import mcp_verify
else:
    import mcp_verify


# ── Config ─────────────────────────────────────────────────────────────────────

def _load_env():
    candidates = [
        Path(__file__).parent / ".env",
        Path(__file__).parent.parent / ".env",
    ]
    for p in candidates:
        if p.exists():
            for line in p.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())


_load_env()

API_KEY = os.environ.get("BINANCE_API_KEY", "")
API_SECRET = os.environ.get("BINANCE_API_SECRET", "")

WORKDIR = Path(__file__).parent
STATE_FILE = WORKDIR / "state.json"
SCANNER_URL = "http://localhost:8080/api/latest"

# ── Risk models (daily loss cap only; open-count is not limited) ──────────────

RISK_MODELS = {
    "defensive": {
        "risk_pct": 0.01,
        "daily_loss_cap": 0.02,
        "desc": "1% risk per trade, 2% daily cap",
    },
    "balanced": {
        "risk_pct": 0.02,
        "daily_loss_cap": 0.05,
        "desc": "2% risk per trade, 5% daily cap",
    },
    "aggressive": {
        "risk_pct": 0.03,
        "daily_loss_cap": 0.08,
        "desc": "3% risk per trade, 8% daily cap",
    },
}

MAX_POSITIONS = 4
MIN_SCORE = 45
MAX_CHG_24H = 80.0
MIN_MC = 500_000
LS_MAX = 6.0

# Reject entry when the scanner data backing a candidate is older than this
# many minutes. The scanner stamps each row with ``scanned_at`` (epoch seconds)
# on every full scan (~15-30 min cycle); a value comfortably above one cycle
# means the scanner is stale/stuck and must not drive a real order.
SCAN_MAX_AGE_MIN = float(os.environ.get("AUTOTRADE_SCAN_MAX_AGE_MIN", "30"))

# After the scanner picks candidates, re-check the finalist against live
# Binance data (MCP first, same-source REST fallback) before opening.
MCP_VERIFY_ENABLED = True
MCP_VERIFY_MAX = 5

# Bluechip exemption replaces the score>=45 gate only; every other hard gate
# still applies.
BLUECHIP_VOL = 100_000_000
BLUECHIP_LS = 4.0
BLUECHIP_FUNDING = 0.003

OI_DIVERGENCE = -0.05
ADX_MIN = 20
EMA_TREND_PERIOD = 50
ATR_PERIOD = 14

SL_ATR_MULT = 2.0
SL_MIN = 0.05
TP_ATR_MULT = 4.0
TP_MIN = 0.08
EMERGENCY_LOSS_PCT = 0.08
EXTREME_FUNDING_EXIT = 0.01

# Five signal tiers -> three sizing tiers.
SIGNAL_CONFIG = {
    "STRONG": {"margin_pct": 0.10, "leverage": 10},
    "MODERATE": {"margin_pct": 0.075, "leverage": 8},
    "WEAK": {"margin_pct": 0.05, "leverage": 5},
}

MAX_NOTIONAL_RATIO = 1.0
MAX_LEVERAGE = 20
LIQUIDATION_SAFETY = 0.9

# Trend mode: when BTC/ETH are trending, prefer pullback entries near EMA50
# instead of funding-rate reversal signals.
TREND_MODE_ENABLED = True
TREND_MARKET_SYMBOLS = ("BTCUSDT", "ETHUSDT")
TREND_ADX_MIN = 25.0
TREND_ER_MIN = 0.35
TREND_ENTRY_MAX_ABOVE_EMA = 0.03
TREND_ATR_SL_MULT = 2.0
TREND_TP_ATR_MULT = 4.0
TREND_TRAILING_ATR_MULT = 1.5
TREND_TRAILING_MIN = 0.03

FEES_TAKER = 0.0005
FEES_MAKER = 0.0002


# ── Exchange singleton ─────────────────────────────────────────────────────────

_exchange: Optional[ccxt.Exchange] = None


def get_exchange() -> ccxt.Exchange:
    global _exchange
    if _exchange is None:
        _exchange = ccxt.binance({
            "apiKey": API_KEY,
            "secret": API_SECRET,
            "options": {"defaultType": "future"},
            "enableRateLimit": True,
        })
        _exchange.load_markets()
    return _exchange


def to_ccxt_symbol(raw: str) -> str:
    """'BTCUSDT' -> 'BTC/USDT:USDT'"""
    if "/" in raw:
        return raw
    if raw.endswith("USDT"):
        return f"{raw[:-4]}/USDT:USDT"
    return raw


def to_binance_symbol(raw: str) -> str:
    """'BTC/USDT:USDT' -> 'BTCUSDT'"""
    return raw.replace("/USDT:USDT", "USDT").replace("/USDT", "USDT")


# ── State ──────────────────────────────────────────────────────────────────────

def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text())
        except Exception:
            data = {}
    else:
        data = {}

    data.setdefault("phase", 1)
    data.setdefault("model", "balanced")
    data.setdefault("daily_start_balance", 0)
    data.setdefault("daily_loss", 0.0)
    data.setdefault("daily_trades", 0)
    data.setdefault("last_reset", "")
    data.setdefault("stopped", False)
    data.setdefault("consecutive_losses", 0)
    data.setdefault("_defensive_wins", 0)
    data.setdefault("_agg_used", False)
    data.setdefault("opened_today", {"date": "", "symbols": []})
    data.setdefault("trade_log", [])
    return data


def save_state(s: dict):
    STATE_FILE.write_text(json.dumps(s, indent=2, default=str))


def reset_daily(s: dict, balance: float):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if s.get("last_reset") != today:
        s["daily_start_balance"] = balance
        s["daily_loss"] = 0.0
        s["daily_trades"] = 0
        s["last_reset"] = today
        s["stopped"] = False
        s["opened_today"] = {"date": today, "symbols": []}
    if not s.get("daily_start_balance"):
        s["daily_start_balance"] = balance
    if s.get("opened_today", {}).get("date") != today:
        s["opened_today"] = {"date": today, "symbols": []}


def determine_model_and_phase(s: dict, balance: float) -> tuple[str, int]:
    if balance >= 700:
        s["phase"] = 3
    elif balance >= 400:
        s["phase"] = 2
    else:
        s["phase"] = 1
    if balance < 350 and s.get("phase", 1) > 1:
        s["phase"] = 1

    consecutive = s.get("consecutive_losses", 0)

    if s.get("model") == "aggressive" and s.get("_agg_used", False):
        s["model"] = "balanced"
        s["_agg_used"] = False

    if consecutive >= 3:
        s["model"] = "defensive"
    elif (
        s.get("model") == "defensive"
        and consecutive == 0
        and s.get("_defensive_wins", 0) >= 2
    ):
        s["model"] = "balanced"
        s["_defensive_wins"] = 0
    elif s.get("model") not in RISK_MODELS:
        s["model"] = "balanced"

    return s["model"], s["phase"]


def check_circuit_breaker(s: dict, balance: float) -> bool:
    cfg = RISK_MODELS.get(s.get("model", "balanced"), RISK_MODELS["balanced"])
    start_bal = s.get("daily_start_balance") or balance
    loss_pct = s.get("daily_loss", 0.0) / max(start_bal, 1.0)
    if loss_pct >= cfg["daily_loss_cap"]:
        s["stopped"] = True
        save_state(s)
        return True
    return False


def validate_trade(s: dict, balance: float, margin_usd: float) -> tuple[bool, str]:
    if s.get("stopped"):
        return False, "stopped - daily loss cap triggered"
    if margin_usd > balance * 0.9:
        return False, f"margin ${margin_usd:.2f} exceeds 90% of balance"
    return True, "ok"


# ── Position sizing ────────────────────────────────────────────────────────────

def position_params(
    balance: float,
    signal: str,
    risk_pct: float,
    stop_loss_pct: float,
) -> tuple[float, float, int]:
    """
    Risk-first sizing.

    notional = balance * risk_pct / stop_loss_pct
    leverage is capped so stop_loss_pct * leverage <= LIQUIDATION_SAFETY.
    """
    cfg = SIGNAL_CONFIG.get(signal, SIGNAL_CONFIG["WEAK"])
    sl = max(stop_loss_pct, 0.001)
    notional = balance * risk_pct / sl
    notional = min(notional, balance * MAX_NOTIONAL_RATIO)

    max_lev_from_sl = int(LIQUIDATION_SAFETY / sl)
    leverage = min(cfg["leverage"], max_lev_from_sl, MAX_LEVERAGE)
    leverage = max(leverage, 1)

    margin = notional / leverage
    return round(notional, 2), round(margin, 2), leverage


# ── Technical indicators (1h OHLCV) ───────────────────────────────────────────

def _ema(values: list[float], period: int) -> float:
    if not values:
        return 0.0
    if len(values) < period:
        return sum(values) / len(values)
    k = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = v * k + ema * (1 - k)
    return ema


def _atr(ohlcv: list[list], period: int = ATR_PERIOD) -> float:
    trs = []
    for i in range(1, len(ohlcv)):
        h, l, pc = ohlcv[i][2], ohlcv[i][3], ohlcv[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if not trs:
        return 0.0
    recent = trs[-period:]
    return sum(recent) / len(recent)


def _efficiency_ratio(ohlcv: list[list], period: int = ATR_PERIOD) -> float:
    """Kaufman ER: clean trend ≈ 1, noisy market ≈ 0."""
    if len(ohlcv) < period + 1:
        return 0.0
    closes = [float(b[4]) for b in ohlcv][-(period + 1):]
    net = abs(closes[-1] - closes[0])
    total = sum(abs(closes[i] - closes[i - 1]) for i in range(1, len(closes)))
    return net / total if total > 0 else 0.0


def _adx(highs: list[float], lows: list[float], closes: list[float], period: int = ATR_PERIOD) -> float:
    n = len(highs)
    if n < period * 2 + 1:
        return 0.0

    trs, pdms, ndms = [], [], []
    for i in range(1, n):
        up = highs[i] - highs[i - 1]
        down = lows[i - 1] - lows[i]
        plus = up if (up > down and up > 0) else 0.0
        minus = down if (down > up and down > 0) else 0.0
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)
        pdms.append(plus)
        ndms.append(minus)

    atr = sum(trs[:period]) / period
    pdi = sum(pdms[:period]) / period
    ndi = sum(ndms[:period]) / period

    def _dx(p: float, nd: float) -> float:
        total = p + nd
        return 100.0 * abs(p - nd) / total if total > 0 else 0.0

    adx = _dx(pdi, ndi)
    for i in range(period, len(trs)):
        atr = (atr * (period - 1) + trs[i]) / period
        pdi = (pdi * (period - 1) + pdms[i]) / period
        ndi = (ndi * (period - 1) + ndms[i]) / period
        adx = (adx * (period - 1) + _dx(pdi, ndi)) / period
    return adx


def fetch_technicals(symbol: str) -> dict:
    """Fetch 1h OHLCV and return ADX14/EMA50/ATR14. Fails closed on API errors."""
    try:
        ex = get_exchange()
        sym = to_ccxt_symbol(symbol)
        bars = ex.fetch_ohlcv(sym, timeframe="1h", limit=100)
        if not bars or len(bars) < 60:
            return {}

        highs = [float(b[2]) for b in bars]
        lows = [float(b[3]) for b in bars]
        closes = [float(b[4]) for b in bars]
        last = closes[-1]
        ema50 = _ema(closes, EMA_TREND_PERIOD)
        atr = _atr(bars, ATR_PERIOD)
        adx = _adx(highs, lows, closes, ATR_PERIOD)
        er = _efficiency_ratio(bars, ATR_PERIOD)
        atr_pct = atr / last if last > 0 else 0.0

        return {
            "ema50": ema50,
            "last_close": last,
            "atr14": atr,
            "atr_pct": atr_pct,
            "adx14": adx,
            "er": er,
            "price_above_ema50": last > ema50,
            "adx_ok": adx >= ADX_MIN,
        }
    except Exception as e:
        sys.stderr.write(f"[technicals] {symbol} error: {e}\n")
        return {}


def market_trend_enabled() -> bool:
    """Enable trend mode only when all market anchors agree on an uptrend."""
    if not TREND_MODE_ENABLED:
        return False
    for symbol in TREND_MARKET_SYMBOLS:
        tech = fetch_technicals(symbol)
        if not tech:
            return False
        if not tech["price_above_ema50"]:
            return False
        if tech["adx14"] < TREND_ADX_MIN:
            return False
        if tech.get("er", 0) < TREND_ER_MIN:
            return False
    return True


# ── Entry signal ───────────────────────────────────────────────────────────────

def scan_freshness_reason(coin: dict, now: Optional[float] = None) -> Optional[str]:
    """Return a reason string if ``coin`` is backed by stale scan data, else None.

    The scanner stamps each row with ``scanned_at`` (epoch seconds). Rows
    without that field (legacy/pre-scan_worker-v5) cannot be proven stale, so
    they are allowed through; production rows always carry the timestamp.
    """
    ts = coin.get("scanned_at")
    if not ts:
        return None
    try:
        age_sec = (now if now is not None else time.time()) - float(ts)
    except (TypeError, ValueError):
        return None
    max_age_sec = SCAN_MAX_AGE_MIN * 60.0
    if age_sec > max_age_sec:
        return (
            f"stale scan data: {age_sec:.0f}s old > "
            f"{SCAN_MAX_AGE_MIN:.0f}min threshold"
        )
    return None


def analyze_opportunity(
    coin: dict,
    held: list[str],
    opened_today: list[str],
    balance: float,
    risk_pct: float = 0.01,
    trend_mode: bool = False,
) -> tuple[Optional[dict], list[str]]:
    symbol = coin.get("symbol", "")
    score = float(coin.get("score") or 0)
    funding = float(coin.get("funding_rate") or 0)
    chg24 = float(coin.get("price_change_pct") or 0)
    mc = float(coin.get("market_cap") or 0)
    volume = float(coin.get("volume_24h") or 0)
    oi_mc = float(coin.get("oi_mc_ratio") or 0)
    if oi_mc <= 0:
        oi_mc = float(coin.get("oi_mc_pct") or 0) / 100
    ls = float(coin.get("ls_ratio") or 0)
    oi_delta = coin.get("oi_delta")
    skip: list[str] = []

    if coin.get("data_invalid"):
        return None, [
            f"data invalid: {coin.get('data_invalid_reason') or 'unknown'}"
        ]

    stale = scan_freshness_reason(coin)
    if stale:
        return None, [stale]

    # Already held / already opened today.
    if symbol in held:
        return None, ["already held"]
    if symbol in opened_today:
        return None, ["opened today already"]

    # Bluechip exemption: only replaces the score gate.
    bluechip = (
        volume >= BLUECHIP_VOL
        and 0 < ls < BLUECHIP_LS
        and abs(funding) <= BLUECHIP_FUNDING
    )
    if not trend_mode and score < MIN_SCORE and not bluechip:
        return None, [f"score {score:.1f} < {MIN_SCORE} and no bluechip exemption"]

    if abs(chg24) > MAX_CHG_24H:
        return None, [f"24h extreme move ({chg24:.0f}%)"]

    if mc <= 0 or mc < MIN_MC:
        return None, [f"market cap ${mc:,.0f} < ${MIN_MC:,.0f}"]

    # OI divergence: OI shrinking while price rises.
    if oi_delta is not None and oi_delta < OI_DIVERGENCE and chg24 > 0:
        return None, [f"OI divergence: oi_delta={oi_delta:.2%}, price up {chg24:.1f}%"]

    # Long/short must be known and not over-crowded.
    if ls <= 0 or ls > LS_MAX:
        return None, [f"LS unknown or too crowded ({ls:.2f})"]

    tech = fetch_technicals(symbol)
    if not tech:
        return None, ["technical data unavailable (ADX/EMA50 gate failed closed)"]
    if not tech.get("adx_ok"):
        return None, [f"ADX {tech.get('adx14', 0):.1f} < {ADX_MIN}"]
    if not tech.get("price_above_ema50"):
        return None, ["price below EMA50(1h)"]

    if trend_mode:
        if tech["adx14"] < TREND_ADX_MIN:
            return None, ["trend mode: ADX below trend threshold"]
        if tech["er"] < TREND_ER_MIN:
            return None, ["trend mode: efficiency ratio too low"]
        above_ema = tech["last_close"] - tech["ema50"]
        if above_ema > tech["ema50"] * TREND_ENTRY_MAX_ABOVE_EMA:
            return None, ["trend mode: extended above EMA50"]
        signal, tier = "TREND", "TREND"
        reason = (
            f"TREND: pullback near EMA50 ADX={tech['adx14']:.0f} "
            f"ER={tech['er']:.2f}"
        )
    else:
        # Five-tier funding signal grading, highest priority first.
        strong = oi_mc > 0.10 and funding < -0.003 and ls < 1.5
        moderate = oi_mc > 0.10 and ls > 4 and -5 <= chg24 <= 5
        weak_bias = score > 55 and oi_mc > 0.05
        weak_safe = score > 50 and mc > 5_000_000

        if strong:
            signal, tier, reason = "STRONG", "STRONG", (
                f"STRONG: OI/MC={oi_mc:.0%} fund={funding:.3%} LS={ls:.2f}"
            )
        elif moderate:
            signal, tier, reason = "MODERATE", "MODERATE", (
                f"MODERATE: OI/MC={oi_mc:.0%} LS={ls:.2f} chg24={chg24:.1f}%"
            )
        elif weak_bias:
            signal, tier, reason = "WEAK", "WEAK-bias", (
                f"WEAK-bias: score={score:.1f} OI/MC={oi_mc:.0%}"
            )
        elif weak_safe:
            signal, tier, reason = "WEAK", "WEAK-safe", (
                f"WEAK-safe: score={score:.1f} MC=${mc:,.0f}"
            )
        elif bluechip:
            signal, tier, reason = "WEAK", "WEAK-bluechip", (
                f"WEAK-bluechip: vol=${volume:,.0f} LS={ls:.2f} fund={funding:.3%}"
            )
        else:
            return None, ["no signal grade matched"]

    if trend_mode:
        sl_pct = max(TREND_ATR_SL_MULT * tech["atr_pct"], SL_MIN)
        tp_pct = max(TREND_TP_ATR_MULT * tech["atr_pct"], TP_MIN)
    else:
        sl_pct = max(SL_ATR_MULT * tech["atr_pct"], SL_MIN)
        tp_pct = max(TP_ATR_MULT * tech["atr_pct"], TP_MIN)
        trailing_percent = None
        use_trailing = False
    if trend_mode:
        trailing_percent = max(
            TREND_TRAILING_ATR_MULT * tech["atr_pct"], TREND_TRAILING_MIN
        )
        use_trailing = True
    notional, margin, leverage = position_params(
        balance, signal, risk_pct, sl_pct
    )

    return {
        "symbol": symbol,
        "direction": "buy",
        "signal": signal,
        "tier": tier,
        "mode": "trend" if trend_mode else "funding",
        "notional_usd": notional,
        "margin_usd": margin,
        "leverage": leverage,
        "stop_loss_pct": sl_pct,
        "take_profit_pct": tp_pct,
        "use_trailing": use_trailing,
        "trailing_percent": trailing_percent,
        "score": score,
        "funding": funding,
        "oi_mc": oi_mc,
        "ls_ratio": ls,
        "reason": reason,
        "tech": tech,
        "scanner_coin": coin,
    }, []


# ── Exit logic ─────────────────────────────────────────────────────────────────

def check_exit(pos: dict, coins: list[dict]) -> tuple[bool, str]:
    """Long-only exit rules: ATR TP fallback, -8% emergency, extreme funding."""
    sym = to_binance_symbol(pos.get("symbol", ""))
    entry = float(pos.get("entryPrice", 0) or 0)
    pnl_pct = 0.0
    funding_now = 0.0

    cur = 0.0
    for c in coins:
        if c.get("symbol") == sym:
            cur = float(c.get("mark_price") or 0)
            funding_now = float(c.get("funding_rate") or 0)
            break

    if cur > 0 and entry > 0:
        pnl_pct = (cur - entry) / entry

        if pnl_pct <= -EMERGENCY_LOSS_PCT:
            return True, f"emergency close {pnl_pct:.1%}"

        tech = fetch_technicals(sym)
        if tech and tech.get("atr_pct", 0) > 0:
            tp_pct = max(TP_ATR_MULT * tech["atr_pct"], TP_MIN)
            if pnl_pct >= tp_pct:
                return True, f"ATR TP {pnl_pct:.1%} >= {tp_pct:.1%}"

    # Long only: positive funding above 1% means we are paying too much.
    if funding_now > EXTREME_FUNDING_EXIT:
        return True, f"extreme funding {funding_now:.2%} - exit before settlement"

    return False, ""


# ── Realized PnL ───────────────────────────────────────────────────────────────

def fetch_realized_pnl(symbol: str, since_ms: int) -> float:
    try:
        ex = get_exchange()
        sym = to_ccxt_symbol(symbol)
        trades = ex.fetch_my_trades(sym, since=since_ms, limit=50)
        total = 0.0
        for t in trades:
            info = t.get("info", {})
            rpnl = info.get("realizedPnl") or info.get("realizedPNL")
            if rpnl is not None:
                try:
                    total += float(rpnl)
                except (ValueError, TypeError):
                    pass
        return round(total, 4)
    except Exception as e:
        sys.stderr.write(f"[pnl] fetch_realized_pnl({symbol}): {e}\n")
        return 0.0


def recalculate_daily_loss(state: dict) -> None:
    try:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        ex = get_exchange()
        if hasattr(ex, "fetch_income_history"):
            incomes = ex.fetch_income_history("USDT", limit=200)
        elif hasattr(ex, "fapiPrivateGetIncome"):
            raw = ex.fapiPrivateGetIncome({"limit": 200})
            incomes = [
                {
                    "timestamp": item.get("time"),
                    "type": item.get("incomeType"),
                    "income": item.get("income"),
                    "info": item,
                }
                for item in raw
            ]
        else:
            return
        losses = 0.0
        for item in incomes:
            ts = item.get("timestamp")
            if not ts:
                continue
            if datetime.fromtimestamp(ts / 1000, timezone.utc).strftime("%Y-%m-%d") != today:
                continue
            income_type = item.get("type") or (item.get("info") or {}).get("incomeType")
            if income_type != "REALIZED_PNL":
                continue
            income = float(item.get("income", 0) or 0)
            if income < 0:
                losses += abs(income)
        if losses > 0:
            state["daily_loss"] = round(losses, 4)
    except Exception as e:
        sys.stderr.write(f"[pnl] recalculate_daily_loss: {e}\n")


# ── Order execution ────────────────────────────────────────────────────────────

def _is_4130(e: Exception) -> bool:
    msg = str(e)
    return "-4130" in msg or "ReduceOnly Order is rejected" in msg or "residual" in msg.lower()


def _cancel_open_orders(ex: ccxt.Exchange, sym: str):
    try:
        for o in ex.fetch_open_orders(sym):
            try:
                ex.cancel_order(o["id"], sym)
            except Exception:
                pass
    except Exception:
        pass


def _place_bracket(
    ex: ccxt.Exchange,
    sym: str,
    qty: float,
    sl_px: float,
    tp_px: float,
    trailing_percent: Optional[float] = None,
) -> tuple[Optional[dict], Optional[dict]]:
    """
    Place STOP_MARKET + TAKE_PROFIT_MARKET together.

    On -4130/residual errors, cancel all residual orders and retry the whole
    bracket once. TP-only non-4130 failure is non-fatal (SL is already live).
    """
    sl_side = "sell"
    last_err: Optional[Exception] = None

    for _attempt in range(2):
        try:
            sl = ex.create_order(
                sym, "stop_market", sl_side, qty,
                params={
                    "stopPrice": sl_px,
                    "reduceOnly": True,
                    "workingType": "MARK_PRICE",
                    "priceProtect": True,
                },
            )
            try:
                if trailing_percent is not None:
                    tp = ex.create_trailing_percent_order(
                        sym, "market", sl_side, qty,
                        None, trailing_percent,
                        params={
                            "reduceOnly": True,
                            "workingType": "MARK_PRICE",
                            "priceProtect": True,
                        },
                    )
                else:
                    tp = ex.create_order(
                        sym, "take_profit_market", sl_side, qty,
                        params={
                            "stopPrice": tp_px,
                            "reduceOnly": True,
                            "workingType": "MARK_PRICE",
                            "priceProtect": True,
                        },
                    )
                return sl, tp
            except Exception as e:
                if _is_4130(e):
                    _cancel_open_orders(ex, sym)
                    last_err = e
                    continue
                sys.stderr.write(f"[warn] TP placement failed (SL remains): {e}\n")
                return sl, None
        except Exception as e:
            if _is_4130(e):
                _cancel_open_orders(ex, sym)
                last_err = e
                continue
            raise

    raise RuntimeError(f"SL/TP placement failed after residual retry: {last_err}")


def _find_order_by_client_id(
    ex: ccxt.Exchange, sym: str, client_id: str
) -> Optional[dict]:
    """Return the order placed under ``client_id``, or None if not found.

    Used for entry-order idempotency: after a network error/timeout on
    ``create_order``, the order may still have reached the exchange. We look it
    up by ``clientOrderId`` before falling back to any new market order so a
    retry can never double-fill.
    """
    for method_name in ("fetch_open_orders", "fetch_closed_orders", "fetch_orders"):
        method = getattr(ex, method_name, None)
        if method is None:
            continue
        try:
            orders = method(sym)
        except Exception:
            continue
        for o in orders or []:
            info = o.get("info", {}) or {}
            oid = info.get("clientOrderId") or o.get("clientOrderId")
            if oid == client_id:
                return o
    return None


def _protection_covered_qty(orders, fallback_qty: float) -> float:
    """Sum the notional/qty covered by protective (SL/TP/trailing) orders.

    Orders that report no quantity (some ccxt responses omit it) are assumed to
    cover ``fallback_qty`` — the size each bracket leg was requested for — so a
    missing field never triggers a false fail-safe close.
    """
    covered = 0.0
    for o in orders:
        if not o:
            continue
        qty = o.get("amount")
        if qty is None:
            qty = o.get("filled")
        if qty is None:
            covered += fallback_qty
        else:
            covered += abs(float(qty))
    return covered


def open_position(
    symbol: str,
    notional_usd: float,
    leverage: int,
    stop_loss_pct: float,
    take_profit_pct: float,
    use_trailing: bool = False,
    trailing_percent: Optional[float] = None,
) -> dict:
    ex = get_exchange()
    sym = to_ccxt_symbol(symbol)

    try:
        ex.set_leverage(leverage, sym)
    except Exception as e:
        sys.stderr.write(f"[open] set_leverage warning: {e}\n")

    ticker = ex.fetch_ticker(sym)
    price = float(ticker["last"] or ticker["close"] or 0)
    if price <= 0:
        raise ValueError(f"Could not determine price for {symbol}")

    qty_raw = notional_usd / price
    qty = float(ex.amount_to_precision(sym, qty_raw))
    if qty <= 0:
        raise ValueError(f"Computed quantity is zero for {symbol} notional={notional_usd}")

    # Entry: limit then market fallback. A stable clientOrderId makes the entry
    # idempotent — if create_order times out after the order already reached the
    # exchange, we reconcile by clientOrderId and only ever buy the unfilled
    # remainder, so a retry can never double-fill.
    client_id = f"autotrade-{symbol}-{int(time.time() * 1000)}"
    filled_qty = 0.0
    filled_cost = 0.0

    def _record_fill(order: dict):
        nonlocal filled_qty, filled_cost
        fq = float(order.get("filled") or order.get("amount") or 0)
        fc = float(order.get("cost") or 0) or (
            fq * float(order.get("average") or price)
        )
        filled_qty += fq
        filled_cost += fc

    try:
        limit_px = float(ex.price_to_precision(sym, price * 0.999))
        limit_order = ex.create_order(
            sym, "limit", "buy", qty, limit_px,
            params={"newClientOrderId": client_id},
        )
        time.sleep(3)
        order = ex.fetch_order(limit_order["id"], sym)
        _record_fill(order)

        if order["status"] != "closed":
            ex.cancel_order(limit_order["id"], sym)
            remaining = qty - filled_qty
            if remaining > 0:
                _record_fill(ex.create_order(sym, "market", "buy", remaining))
    except Exception as e:
        sys.stderr.write(
            f"[open] entry order raised ({e}); reconciling via clientOrderId\n"
        )
        existing = _find_order_by_client_id(ex, sym, client_id)
        if existing is not None:
            _record_fill(existing)
            if existing.get("status") != "closed":
                try:
                    ex.cancel_order(existing["id"], sym)
                except Exception:
                    pass
                remaining = qty - filled_qty
                if remaining > 0:
                    _record_fill(ex.create_order(sym, "market", "buy", remaining))
        else:
            # Legacy safety net: no clientOrderId record found, reconcile
            # against the actual position before any fallback market order.
            try:
                existing_qty = sum(
                    abs(float(p.get("contracts", 0) or 0))
                    for p in ex.fetch_positions([sym])
                )
            except Exception:
                existing_qty = 0.0
            filled_qty = existing_qty
            filled_cost = existing_qty * price
            remaining = qty - filled_qty
            if remaining > 0:
                _record_fill(ex.create_order(sym, "market", "buy", remaining))

    if filled_qty <= 0:
        raise ValueError(f"Entry produced zero filled quantity for {symbol}")

    open_price = filled_cost / filled_qty if filled_qty > 0 else price
    cost = filled_cost
    open_ts = int(time.time() * 1000)

    sl_px = float(ex.price_to_precision(sym, open_price * (1 - stop_loss_pct)))
    tp_px = float(ex.price_to_precision(sym, open_price * (1 + take_profit_pct)))

    try:
        sl_order, tp_order = _place_bracket(
            ex, sym, filled_qty, sl_px, tp_px,
            trailing_percent=(
                trailing_percent if use_trailing else None
            ),
        )
        # Fail-safe: protective orders must cover the whole position. A short
        # SL/TP (e.g. partially placed bracket) would leave the position
        # exposed; close it instead of holding an unprotected position.
        protected_qty = _protection_covered_qty([sl_order, tp_order], filled_qty)
        if protected_qty + 1e-9 < filled_qty:
            raise RuntimeError(
                f"protection coverage {protected_qty} < position {filled_qty}"
            )
        try:
            actual_qty = sum(
                abs(float(p.get("contracts", 0) or 0))
                for p in ex.fetch_positions([sym])
            )
        except Exception:
            actual_qty = filled_qty
        tolerance = max(filled_qty * 0.01, 1e-8)
        if abs(actual_qty - filled_qty) > tolerance:
            raise RuntimeError(
                f"position quantity mismatch: expected {filled_qty}, actual {actual_qty}"
            )
    except Exception as e:
        # SL could not be verified: close the entry immediately.
        sys.stderr.write(f"[CRITICAL] SL placement failed for {symbol}: {e} - closing entry\n")
        try:
            positions = ex.fetch_positions([sym])
            close_qty = sum(
                abs(float(p.get("contracts", 0) or 0)) for p in positions
            )
            if close_qty <= 0:
                close_qty = filled_qty
            ex.create_order(sym, "market", "sell", close_qty, params={"reduceOnly": True})
        except Exception as ce:
            sys.stderr.write(f"[CRITICAL] emergency close also failed: {ce}\n")
        raise RuntimeError(f"SL failed for {symbol}: {e}") from e

    return {
        "symbol": symbol,
        "ccxt_symbol": sym,
        "side": "long",
        "entry_price": open_price,
        "notional_usd": cost,
        "quantity": filled_qty,
        "leverage": leverage,
        "stop_loss": sl_px,
        "take_profit": tp_px,
        "open_ts_ms": open_ts,
        "time": datetime.now(timezone.utc).isoformat(),
    }


def close_position(symbol: str) -> int:
    ex = get_exchange()
    sym_ccxt = to_ccxt_symbol(symbol)
    close_ts = int(time.time() * 1000)

    try:
        positions = ex.fetch_positions([sym_ccxt])
    except Exception:
        positions = ex.fetch_positions()

    for p in positions:
        contracts = abs(float(p.get("contracts", 0) or 0))
        if contracts <= 0:
            continue
        close_dir = "sell" if p.get("side", "long") == "long" else "buy"

        _cancel_open_orders(ex, sym_ccxt)

        try:
            t = ex.fetch_ticker(sym_ccxt)
            lp = float(t["bid"] if close_dir == "sell" else t["ask"])
            lp = float(ex.price_to_precision(sym_ccxt, lp))
            lo = ex.create_order(
                sym_ccxt, "limit", close_dir, contracts, lp,
                params={"reduceOnly": True},
            )
            time.sleep(2)
            o_check = ex.fetch_order(lo["id"], sym_ccxt)
            if o_check["status"] != "closed":
                ex.cancel_order(lo["id"], sym_ccxt)
                raise Exception("limit close not filled")
        except Exception:
            ex.create_order(
                sym_ccxt, "market", close_dir, contracts,
                params={"reduceOnly": True},
            )

    return close_ts


# ── Scanner feed ───────────────────────────────────────────────────────────────

def get_scanner_top(n: int = 30) -> list[dict]:
    try:
        r = requests.get(SCANNER_URL, timeout=10)
        payload = r.json()
        if isinstance(payload, list):
            return payload[:n]
        return payload.get("data", [])[:n]
    except Exception as e:
        sys.stderr.write(f"[scanner] get_scanner_top: {e}\n")
        return []


def get_balance() -> float:
    b = get_exchange().fetch_balance()
    return float((b.get("USDT") or {}).get("free", 0) or 0)


def get_account_equity() -> float:
    """Wallet balance + unrealized PnL, used for risk sizing and circuit breaker."""
    b = get_exchange().fetch_balance()
    wallet = float((b.get("USDT") or {}).get("total", 0) or 0)
    if wallet <= 0:
        wallet = float((b.get("USDT") or {}).get("free", 0) or 0)
    try:
        unreal = sum(
            float(p.get("unrealizedPnl") or 0)
            for p in get_active_positions()
        )
    except Exception:
        unreal = 0.0
    return wallet + unreal


def get_active_positions() -> list[dict]:
    raw = get_exchange().fetch_positions()
    return [p for p in raw if abs(float(p.get("contracts", 0) or 0)) > 0]


# ── Main loop ──────────────────────────────────────────────────────────────────

def run():
    state = load_state()
    balance = get_account_equity()
    reset_daily(state, balance)
    recalculate_daily_loss(state)

    model, phase = determine_model_and_phase(state, balance)
    model_cfg = RISK_MODELS[model]
    positions = get_active_positions()
    coins = get_scanner_top(30)
    trend_mode = market_trend_enabled()

    if not coins:
        print("[autotrade] No scanner data - aborting")
        return

    # Step 1: exits.
    for pos in positions:
        raw_sym = to_binance_symbol(pos.get("symbol", ""))
        try:
            should_close, reason = check_exit(pos, coins)
        except Exception as e:
            sys.stderr.write(f"[exit-check] {raw_sym}: {e}\n")
            continue

        if should_close:
            print(f"[autotrade] CLOSE {raw_sym}: {reason}")
            try:
                close_ts = close_position(raw_sym)
                open_ts = int(pos.get("_open_ts_ms", close_ts - 3_600_000))
                rpnl = fetch_realized_pnl(raw_sym, since_ms=open_ts)
                print(f"[autotrade] realized PnL {raw_sym}: ${rpnl:.4f}")

                if rpnl < 0:
                    state["consecutive_losses"] = state.get("consecutive_losses", 0) + 1
                    state["daily_loss"] = state.get("daily_loss", 0.0) + abs(rpnl)
                    if state.get("model") == "defensive":
                        state["_defensive_wins"] = 0
                else:
                    state["consecutive_losses"] = 0
                    if state.get("model") == "defensive":
                        state["_defensive_wins"] = state.get("_defensive_wins", 0) + 1

                state["trade_log"].append({
                    "action": "close",
                    "symbol": raw_sym,
                    "reason": reason,
                    "pnl": rpnl,
                    "realized_pnl": rpnl,
                    "time": datetime.now(timezone.utc).isoformat(),
                })
            except Exception as e:
                sys.stderr.write(f"[close] {raw_sym} failed: {e}\n")

    positions = get_active_positions()

    # Step 2: circuit breaker.
    if check_circuit_breaker(state, balance):
        print("[autotrade] Circuit breaker - daily loss cap hit. Stopped for today.")
        save_state(state)
        return

    # Step 3: position slots.
    if len(positions) >= MAX_POSITIONS:
        names = [to_binance_symbol(p["symbol"]) for p in positions]
        print(f"[autotrade] {len(positions)}/{MAX_POSITIONS} slots filled ({', '.join(names)}) - no new entry")
        save_state(state)
        return

    # Step 4: scan for entry.
    held = [to_binance_symbol(p["symbol"]) for p in positions]
    opened_today = state.get("opened_today", {}).get("symbols", [])
    candidates = []
    for coin in coins:
        opp, skips = analyze_opportunity(
            coin,
            held,
            opened_today,
            balance,
            model_cfg["risk_pct"],
            trend_mode,
        )
        if opp:
            candidates.append(opp)
        elif skips:
            sys.stderr.write(f"[skip] {coin.get('symbol', '')} - {', '.join(skips)}\n")
        else:
            sys.stderr.write(f"[skip] {coin.get('symbol', '')} - NO_REASON\n")

    candidates.sort(key=lambda o: o["score"], reverse=True)
    trend_before = sum(1 for c in candidates if c.get("mode") == "trend")
    candidates = tv_filter.apply_trend_filter(candidates)
    trend_after = sum(1 for c in candidates if c.get("mode") == "trend")
    if trend_before or trend_after:
        sys.stderr.write(
            f"[tv_filter] trend candidates {trend_before} -> {trend_after}\n"
        )
    if not candidates:
        print("[autotrade] No qualified candidates")
        save_state(state)
        return

    if MCP_VERIFY_ENABLED:
        best = None
        for cand in candidates[:MCP_VERIFY_MAX]:
            ok_verify, reason_verify, _ = mcp_verify.verify_candidate(
                cand, cand.get("scanner_coin", {})
            )
            if ok_verify:
                best = cand
                sys.stderr.write(
                    f"[mcp] {cand['symbol']} verified: {reason_verify}\n"
                )
                break
            print(f"[autotrade] MCP REJECT {cand['symbol']}: {reason_verify}")
        if best is None:
            print("[autotrade] No qualified candidates after MCP verification")
            save_state(state)
            return
    else:
        best = candidates[0]

    ok, reason = validate_trade(state, balance, best["margin_usd"])
    if not ok:
        print(f"[autotrade] REJECT {best['symbol']}: {reason}")
        save_state(state)
        return

    print(
        f"[autotrade] OPEN {best['symbol']} LONG [{best['mode']}:{best['tier']}] "
        f"notional=${best['notional_usd']:.0f} margin=${best['margin_usd']:.2f} "
        f"lev={best['leverage']}x SL={best['stop_loss_pct']:.1%} "
        f"TP={best['take_profit_pct']:.1%} | {best['reason']}"
    )

    try:
        result = open_position(
            best["symbol"],
            best["notional_usd"],
            best["leverage"],
            best["stop_loss_pct"],
            best["take_profit_pct"],
            use_trailing=best.get("use_trailing", False),
            trailing_percent=best.get("trailing_percent"),
        )
        state["daily_trades"] = state.get("daily_trades", 0) + 1
        opened_today.append(best["symbol"])
        state["opened_today"]["symbols"] = opened_today
        state["trade_log"].append({
            "action": "open",
            "symbol": best["symbol"],
            "tier": best["tier"],
            "signal": best["signal"],
            "mode": best["mode"],
            "notional_usd": best["notional_usd"],
            "margin_usd": best["margin_usd"],
            "leverage": best["leverage"],
            "entry_price": result.get("entry_price"),
            "stop_loss": result.get("stop_loss"),
            "take_profit": result.get("take_profit"),
            "open_ts_ms": result.get("open_ts_ms"),
            "model": model,
            "phase": phase,
            "reason": best["reason"],
            "time": datetime.now(timezone.utc).isoformat(),
        })
    except RuntimeError as e:
        print(f"[autotrade] ABORT {best['symbol']}: {e}")
        state["trade_log"].append({
            "action": "abort",
            "symbol": best["symbol"],
            "reason": str(e),
            "time": datetime.now(timezone.utc).isoformat(),
        })

    # Step 5: summary.
    positions = get_active_positions()
    unreal = sum(float(p.get("unrealizedPnl", 0) or 0) for p in positions)
    print(
        f"[autotrade] Done | Phase:{phase} Model:{model} | "
        f"Bal=${balance:.2f} | Pos={len(positions)}/{MAX_POSITIONS} | "
        f"UnrealPnL=${unreal:.2f} (indicative only) | "
        f"DailyLoss=${state.get('daily_loss', 0):.2f} | "
        f"LossStreak:{state.get('consecutive_losses', 0)}"
    )
    save_state(state)


if __name__ == "__main__":
    run()
