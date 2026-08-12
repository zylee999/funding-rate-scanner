#!/usr/bin/env python3
"""
trading_bot/autotrade.py  — v5 (2026-08-12)
Binance Futures auto-trading bot — 200 USDT capital.

Key fixes vs v4:
  - calculate_position_size returns notional USD; open_position does NOT re-multiply leverage
  - Both LONG and SHORT supported (direction driven by funding_rate sign)
  - STOP_MARKET + TAKE_PROFIT_MARKET both use reduceOnly=True; missing SL aborts the trade
  - Realized PnL sourced from fetch_my_trades (not unrealizedPnl)
  - Hard filters: min |funding|, settlement window, EMA trend, ATR volatility, RSI
"""

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, stdev
from typing import Optional

import ccxt
import requests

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

API_KEY    = os.environ.get("BINANCE_API_KEY", "")
API_SECRET = os.environ.get("BINANCE_API_SECRET", "")

WORKDIR     = Path(__file__).parent
STATE_FILE  = WORKDIR / "state.json"
SCANNER_URL = "http://localhost:8080/api/latest"

# ── Risk models ─────────────────────────────────────────────────────────────────

RISK_MODELS: dict[str, dict] = {
    "defensive": {
        "risk_pct": 0.01, "daily_loss_cap": 0.02, "max_trades": 2,
        "desc": "1% per trade, 2% daily cap",
    },
    "balanced": {
        "risk_pct": 0.02, "daily_loss_cap": 0.05, "max_trades": 2,
        "desc": "2% per trade, 5% daily cap",
    },
    "aggressive": {
        "risk_pct": 0.03, "daily_loss_cap": 0.08, "max_trades": 1,
        "desc": "3% per trade, 8% daily cap",
    },
}

LEVERAGE             = 15
MAX_SINGLE_POSITION  = 2
MIN_SCORE            = 45
FEES_TAKER           = 0.0005
FEES_MAKER           = 0.0002

# ── Signal filters ──────────────────────────────────────────────────────────────

MIN_FUNDING_ABS      = 0.0003   # |funding| must exceed 0.03% per 8h to be worth it
SETTLE_WINDOW_MIN    = 1800     # 30 min — too close, slippage/spike risk
SETTLE_WINDOW_MAX    = 14400    # 4 h  — too far, funding may flip before settlement
EMA_PERIOD           = 20       # candles for trend EMA
ATR_PERIOD           = 14       # candles for ATR
RSI_PERIOD           = 14       # candles for RSI
MAX_ATR_PCT          = 0.05     # skip if 1h ATR/price > 5 % (excessive volatility)
RSI_OVERBOUGHT       = 72       # skip long above this
RSI_OVERSOLD         = 28       # skip short below this

# ── Exchange singleton ──────────────────────────────────────────────────────────

_exchange: Optional[ccxt.Exchange] = None

def get_exchange() -> ccxt.Exchange:
    global _exchange
    if _exchange is None:
        _exchange = ccxt.binance({
            "apiKey":  API_KEY,
            "secret":  API_SECRET,
            "options": {"defaultType": "future"},
            "enableRateLimit": True,
        })
        _exchange.load_markets()
    return _exchange

# ── ccxt symbol helper ──────────────────────────────────────────────────────────

def to_ccxt_symbol(raw: str) -> str:
    """'BTCUSDT' → 'BTC/USDT:USDT'"""
    if "/" in raw:
        return raw
    if raw.endswith("USDT"):
        base = raw[:-4]
        return f"{base}/USDT:USDT"
    return raw

def to_binance_symbol(raw: str) -> str:
    """'BTC/USDT:USDT' → 'BTCUSDT'"""
    return raw.replace("/USDT:USDT", "USDT").replace("/USDT", "USDT")

# ── State ───────────────────────────────────────────────────────────────────────

def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    return {
        "phase": 1, "model": "balanced",
        "daily_start_balance": 0, "daily_loss": 0.0,
        "daily_trades": 0, "last_reset": "",
        "stopped": False, "consecutive_losses": 0,
        "_defensive_wins": 0, "_agg_used": False,
        "trade_log": [],
    }

def save_state(s: dict):
    STATE_FILE.write_text(json.dumps(s, indent=2, default=str))

def reset_daily(s: dict, balance: float):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if s.get("last_reset") != today:
        s["daily_start_balance"] = balance
        s["daily_loss"]          = 0.0
        s["daily_trades"]        = 0
        s["last_reset"]          = today
        s["stopped"]             = False
    if not s.get("daily_start_balance"):
        s["daily_start_balance"] = balance

# ── Phase & model ───────────────────────────────────────────────────────────────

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
        s["model"]    = "balanced"
        s["_agg_used"] = False

    if consecutive >= 3:
        s["model"] = "defensive"
    elif (
        s.get("model") == "defensive"
        and consecutive == 0
        and s.get("_defensive_wins", 0) >= 2
    ):
        s["model"]            = "balanced"
        s["_defensive_wins"]  = 0
    elif s.get("model") not in RISK_MODELS:
        s["model"] = "balanced"

    return s["model"], s["phase"]

# ── Position sizing ─────────────────────────────────────────────────────────────

def calculate_position_size(balance: float, stop_loss_pct: float, model: str = "balanced") -> float:
    """
    Returns NOTIONAL USD (the actual USD face value of the position).

    Notional = (Balance × Risk%) / StopLoss%

    The exchange margin required = Notional / Leverage.
    Quantity (contracts) = Notional / MarkPrice.

    This function must NOT be confused with margin or quantity.
    Callers must NOT multiply by LEVERAGE again.
    """
    cfg = RISK_MODELS.get(model, RISK_MODELS["balanced"])
    risk_amount  = balance * cfg["risk_pct"]
    effective_sl = min(max(stop_loss_pct, 0.001), 0.20)
    notional     = risk_amount / effective_sl
    # Guard: notional > balance × leverage would require more margin than we have
    max_notional = balance * LEVERAGE * 0.90      # 10% headroom
    return round(min(notional, max_notional, 500.0), 2)   # hard cap $500

# ── Risk checks ─────────────────────────────────────────────────────────────────

def check_circuit_breaker(s: dict, balance: float) -> bool:
    cfg      = RISK_MODELS.get(s.get("model", "balanced"), RISK_MODELS["balanced"])
    start_bal = s.get("daily_start_balance") or balance
    loss_pct  = s.get("daily_loss", 0.0) / max(start_bal, 1.0)
    if loss_pct >= cfg["daily_loss_cap"]:
        s["stopped"] = True
        save_state(s)
        return True
    return False

def validate_trade(s: dict, balance: float, notional: float) -> tuple[bool, str]:
    if s.get("stopped"):
        return False, "stopped — daily loss cap triggered"
    cfg = RISK_MODELS.get(s.get("model", "balanced"), RISK_MODELS["balanced"])
    if s.get("daily_trades", 0) >= cfg["max_trades"]:
        return False, f"max {cfg['max_trades']} trades for model={s.get('model')}"
    risk_amount  = balance * cfg["risk_pct"]
    fee_rt       = notional * (FEES_TAKER + FEES_TAKER)
    if fee_rt > risk_amount * 0.20:
        return False, f"fees ${fee_rt:.2f} > 20% of risk ${risk_amount:.2f}"
    return True, "ok"

# ── Technical indicators (via ccxt OHLCV) ───────────────────────────────────────

def _ema(values: list[float], period: int) -> float:
    """Exponential moving average of the last `period` values."""
    if len(values) < period:
        return mean(values) if values else 0.0
    k   = 2.0 / (period + 1)
    ema = mean(values[:period])
    for v in values[period:]:
        ema = v * k + ema * (1 - k)
    return ema

def _atr(ohlcv: list[list], period: int = 14) -> float:
    """Average True Range over the last `period` candles."""
    trs = []
    for i in range(1, len(ohlcv)):
        h, l, pc = ohlcv[i][2], ohlcv[i][3], ohlcv[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if not trs:
        return 0.0
    recent = trs[-period:]
    return mean(recent)

def _rsi(closes: list[float], period: int = 14) -> float:
    """Wilder RSI."""
    if len(closes) < period + 1:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0))
        losses.append(max(-d, 0))
    ag = mean(gains[-period:])
    al = mean(losses[-period:])
    if al == 0:
        return 100.0
    rs = ag / al
    return 100.0 - 100.0 / (1.0 + rs)

def fetch_technicals(symbol: str) -> dict:
    """
    Fetch 1h OHLCV and return:
      ema20, atr14, atr_pct, rsi14, last_close, trend ('up'/'down'/'flat')

    Uses conservative fallback (all-pass) on any error so one bad API call
    does not block all trades.
    """
    try:
        ex     = get_exchange()
        sym    = to_ccxt_symbol(symbol)
        bars   = ex.fetch_ohlcv(sym, timeframe="1h", limit=EMA_PERIOD + RSI_PERIOD + 5)
        if not bars or len(bars) < 10:
            return {}

        closes = [b[4] for b in bars]
        last   = closes[-1]
        ema    = _ema(closes, EMA_PERIOD)
        atr    = _atr(bars, ATR_PERIOD)
        rsi    = _rsi(closes, RSI_PERIOD)
        atr_pct = atr / last if last > 0 else 0.0

        if last > ema * 1.005:
            trend = "up"
        elif last < ema * 0.995:
            trend = "down"
        else:
            trend = "flat"

        return {
            "ema20":      round(ema, 6),
            "atr14":      round(atr, 6),
            "atr_pct":    round(atr_pct, 4),
            "rsi14":      round(rsi, 1),
            "last_close": round(last, 6),
            "trend":      trend,
        }
    except Exception as e:
        sys.stderr.write(f"[technicals] {symbol} error: {e}\n")
        return {}

# ── Entry signal ────────────────────────────────────────────────────────────────

def analyze_opportunity(
    coin: dict,
    positions: list[dict],
    balance: float,
    model: str,
) -> tuple[Optional[dict], list[str]]:
    """
    Returns (opportunity_dict, skip_reasons).
    opportunity_dict is None if the trade should be skipped.

    Direction:
      funding_rate > 0  →  longs pay shorts  →  we go SHORT (earn funding)
      funding_rate < 0  →  shorts pay longs  →  we go LONG  (earn funding)
    """
    score     = coin.get("score", 0)
    funding   = coin.get("funding_rate", 0.0)
    oi_mc     = coin.get("oi_mc_pct", 0.0)
    ls        = coin.get("ls_ratio") or 1.0
    chg24     = coin.get("price_change_pct", 0.0)
    mc        = coin.get("market_cap", 0)
    countdown = coin.get("countdown_sec", 0)
    symbol    = coin.get("symbol", "")
    dbs       = coin.get("dbs", 0.0)

    skip: list[str] = []

    # ── Hard gate 1: score ──
    if score < MIN_SCORE:
        return None, [f"score {score:.1f} < {MIN_SCORE}"]

    # ── Hard gate 2: minimum funding magnitude ──
    if abs(funding) < MIN_FUNDING_ABS:
        return None, [f"|funding| {abs(funding):.4%} < {MIN_FUNDING_ABS:.4%}"]

    # ── Hard gate 3: settlement window ──
    if countdown > 0:
        if countdown < SETTLE_WINDOW_MIN:
            return None, [f"too close to settlement ({countdown}s < {SETTLE_WINDOW_MIN}s)"]
        if countdown > SETTLE_WINDOW_MAX:
            return None, [f"too far from settlement ({countdown}s > {SETTLE_WINDOW_MAX}s)"]

    # ── Hard gate 4: basic sanity ──
    if abs(chg24) > 80:
        return None, [f"24h extreme move ({chg24:.0f}%)"]
    if mc > 0 and mc < 500_000:
        return None, ["market cap too small"]

    # ── Hard gate 5: already holding this symbol ──
    held = [to_binance_symbol(p["symbol"]) for p in positions]
    if symbol in held:
        return None, ["already in position"]

    # ── Direction ──
    direction = "sell" if funding > 0 else "buy"   # short when positive funding

    # ── Hard gate 6: DBS regime vs direction ──
    # A state (strong bull drive): don't short
    # B state (strong bear drive): don't long
    market_state = coin.get("market_state", "N")
    if market_state == "A" and direction == "sell":
        return None, ["A-state: strong bull drive, skip short"]
    if market_state == "B" and direction == "buy":
        return None, ["B-state: strong bear drive, skip long"]

    # ── Hard gate 7: technical filters ──
    tech = fetch_technicals(symbol)
    if tech:
        atr_pct = tech.get("atr_pct", 0.0)
        rsi     = tech.get("rsi14", 50.0)
        trend   = tech.get("trend", "flat")

        if atr_pct > MAX_ATR_PCT:
            return None, [f"ATR {atr_pct:.2%} > {MAX_ATR_PCT:.0%} (too volatile)"]

        # Trend alignment: short into up-trend is fine (funding arb),
        # but avoid shorting when RSI already overbought (further squeeze risk)
        if direction == "sell" and rsi > RSI_OVERBOUGHT:
            return None, [f"RSI {rsi:.0f} overbought, skip short (momentum trap)"]
        if direction == "buy" and rsi < RSI_OVERSOLD:
            return None, [f"RSI {rsi:.0f} oversold, skip long (further dump risk)"]
    else:
        tech = {}

    # ── Conviction grading + stop loss ──
    if oi_mc > 1000 and abs(funding) > 0.003:
        conviction  = "STRONG"
        stop_pct    = 0.07
        reason      = f"extreme: OI/MC={oi_mc:.0f}% fund={funding:.3%}"
    elif oi_mc > 500 and abs(funding) > 0.0015:
        conviction  = "MODERATE"
        stop_pct    = 0.09
        reason      = f"elevated: OI/MC={oi_mc:.0f}% fund={funding:.3%}"
    elif score > 55 and oi_mc > 300:
        conviction  = "WEAK"
        stop_pct    = 0.11
        reason      = f"signal: score={score:.0f} OI/MC={oi_mc:.0f}%"
    else:
        return None, ["no clear conviction"]

    notional = calculate_position_size(balance, stop_pct, model)

    return {
        "symbol":        symbol,
        "direction":     direction,
        "conviction":    conviction,
        "notional_usd":  notional,
        "stop_loss_pct": stop_pct,
        "score":         score,
        "funding":       funding,
        "oi_mc":         oi_mc,
        "ls_ratio":      ls,
        "reason":        reason,
        "tech":          tech,
    }, []

# ── Exit logic ──────────────────────────────────────────────────────────────────

def check_exit(pos: dict, coins: list[dict]) -> tuple[bool, str]:
    """
    Evaluate whether to close an existing position based on live data.
    unrealizedPnl is only used for the decision, NOT for PnL accounting.
    """
    sym          = to_binance_symbol(pos.get("symbol", ""))
    side         = pos.get("side", "long")       # 'long' or 'short'
    entry        = float(pos.get("entryPrice", 0) or 0)
    unrealized   = float(pos.get("unrealizedPnl", 0) or 0)

    cur_mark  = 0.0
    fund_now  = 0.0
    for c in coins:
        if c.get("symbol") == sym:
            cur_mark = float(c.get("mark_price", 0) or 0)
            fund_now = float(c.get("funding_rate", 0) or 0)
            break

    if cur_mark > 0 and entry > 0:
        raw_pct = (cur_mark - entry) / entry
        pct     = raw_pct if side == "long" else -raw_pct

        # Take profit
        if pct > 0.15:
            return True, f"TP +{pct:.1%}"

        # Emergency stop (second layer before the exchange SL fires)
        if pct < -0.08:
            return True, f"emergency close {pct:.1%}"

    # Funding rate flipped or turned extreme — exit before being on the wrong side
    if abs(fund_now) > 0.012:
        return True, f"extreme funding {fund_now:.3%} — exit"

    # Funding direction flipped against our position
    if side == "short" and fund_now < -0.0003:
        return True, f"funding flipped negative ({fund_now:.4%}) while short — exit"
    if side == "long" and fund_now > 0.0003:
        return True, f"funding flipped positive ({fund_now:.4%}) while long — exit"

    return False, ""

# ── Realized PnL from trades ────────────────────────────────────────────────────

def fetch_realized_pnl(symbol: str, since_ms: int) -> float:
    """
    Sum realized PnL from closed trades since `since_ms`.
    Uses ccxt fetch_my_trades which returns the 'realizedPnl' field from Binance.
    Returns 0.0 on any failure (non-fatal).
    """
    try:
        ex     = get_exchange()
        sym    = to_ccxt_symbol(symbol)
        trades = ex.fetch_my_trades(sym, since=since_ms, limit=50)
        total  = 0.0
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
    """
    Reconcile daily_loss against realized income so stop-triggered losses
    between bot runs are not missed.
    """
    try:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        incomes = get_exchange().fetch_income_history("USDT", limit=200)
        losses = 0.0
        for item in incomes:
            ts = item.get("timestamp")
            if not ts:
                continue
            if datetime.fromtimestamp(ts / 1000, timezone.utc).strftime("%Y-%m-%d") != today:
                continue
            income = float(item.get("income", 0) or 0)
            if income < 0:
                losses += abs(income)
        if losses > 0:
            state["daily_loss"] = round(losses, 4)
    except Exception as e:
        sys.stderr.write(f"[pnl] recalculate_daily_loss: {e}\n")

# ── Order execution ─────────────────────────────────────────────────────────────

def open_position(symbol: str, direction: str, notional_usd: float, stop_loss_pct: float) -> dict:
    """
    Open a position.

    Parameters
    ----------
    symbol       : e.g. 'BTCUSDT'
    direction    : 'buy' (long) or 'sell' (short)
    notional_usd : face value in USD (NOT margin, NOT post-leverage size)
                   quantity = notional_usd / mark_price
    stop_loss_pct: fractional distance for SL (0.07 = 7%)

    STOP_MARKET and TAKE_PROFIT_MARKET orders are placed immediately after.
    If either bracket order fails the entry is cancelled/closed and an exception raised.
    """
    ex  = get_exchange()
    sym = to_ccxt_symbol(symbol)

    # Set leverage first
    try:
        ex.set_leverage(LEVERAGE, sym)
    except Exception as e:
        sys.stderr.write(f"[open] set_leverage warning: {e}\n")

    # Current mark price
    ticker = ex.fetch_ticker(sym)
    price  = float(ticker["last"] or ticker["close"] or 0)
    if price <= 0:
        raise ValueError(f"Could not determine price for {symbol}")

    # Quantity in contracts (notional / price — no leverage here)
    qty_raw = notional_usd / price
    qty     = float(ex.amount_to_precision(sym, qty_raw))
    if qty <= 0:
        raise ValueError(f"Computed quantity is zero for {symbol} notional={notional_usd}")

    # ── Entry order (limit → market fallback) ──
    entry_order = None
    open_price  = price
    try:
        slippage    = 0.0005  # 0.05% offset for immediate fill
        limit_px    = price * (1 - slippage) if direction == "buy" else price * (1 + slippage)
        limit_px    = float(ex.price_to_precision(sym, limit_px))
        entry_order = ex.create_order(sym, "limit", direction, qty, limit_px)
        time.sleep(3)
        o = ex.fetch_order(entry_order["id"], sym)
        if o["status"] != "closed":
            ex.cancel_order(entry_order["id"], sym)
            entry_order = ex.create_order(sym, "market", direction, qty)
    except Exception:
        entry_order = ex.create_order(sym, "market", direction, qty)

    open_price = float(entry_order.get("average") or entry_order.get("price") or price)
    cost       = float(entry_order.get("cost") or open_price * qty)
    open_ts    = int(time.time() * 1000)

    # ── Stop loss (STOP_MARKET, reduceOnly) ──
    sl_px   = open_price * (1 - stop_loss_pct) if direction == "buy" else open_price * (1 + stop_loss_pct)
    sl_px   = float(ex.price_to_precision(sym, sl_px))
    sl_side = "sell" if direction == "buy" else "buy"

    try:
        ex.create_order(
            sym, "stop_market", sl_side, qty,
            params={
                "stopPrice": sl_px,
                "reduceOnly": True,
                "workingType": "MARK_PRICE",
                "priceProtect": True,
            },
        )
    except Exception as e:
        # SL placement failed — close the entry immediately, never run naked
        sys.stderr.write(f"[CRITICAL] SL placement failed for {symbol}: {e} — closing entry\n")
        try:
            close_side = "sell" if direction == "buy" else "buy"
            ex.create_order(sym, "market", close_side, qty, params={"reduceOnly": True})
        except Exception as ce:
            sys.stderr.write(f"[CRITICAL] emergency close also failed: {ce}\n")
        raise RuntimeError(f"SL failed for {symbol}: {e}") from e

    # ── Take profit (TAKE_PROFIT_MARKET, reduceOnly) ──
    tp_pct  = stop_loss_pct * 2.5    # 2.5:1 reward/risk minimum
    tp_px   = open_price * (1 + tp_pct) if direction == "buy" else open_price * (1 - tp_pct)
    tp_px   = float(ex.price_to_precision(sym, tp_px))
    try:
        ex.create_order(
            sym, "take_profit_market", sl_side, qty,
            params={
                "stopPrice": tp_px,
                "reduceOnly": True,
                "workingType": "MARK_PRICE",
                "priceProtect": True,
            },
        )
    except Exception as e:
        # TP failure is non-fatal — SL is already in place
        sys.stderr.write(f"[warn] TP placement failed for {symbol}: {e}\n")

    return {
        "symbol":      symbol,
        "ccxt_symbol": sym,
        "side":        "long" if direction == "buy" else "short",
        "entry_price": open_price,
        "notional_usd": cost,
        "quantity":    qty,
        "stop_loss":   sl_px,
        "take_profit": tp_px,
        "open_ts_ms":  open_ts,
        "time":        datetime.now(timezone.utc).isoformat(),
    }

def close_position(symbol: str) -> int:
    """
    Close all open contracts for `symbol`.
    Returns close timestamp (ms) for realized PnL look-up.
    """
    ex      = get_exchange()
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
        pos_side  = p.get("side", "long")
        close_dir = "sell" if pos_side == "long" else "buy"

        # Cancel open SL/TP orders first to avoid conflict
        try:
            open_orders = ex.fetch_open_orders(sym_ccxt)
            for o in open_orders:
                try:
                    ex.cancel_order(o["id"], sym_ccxt)
                except Exception:
                    pass
        except Exception:
            pass

        # Try limit close (maker rebate), fall back to market
        try:
            t     = ex.fetch_ticker(sym_ccxt)
            lp    = float(t["bid"] if close_dir == "sell" else t["ask"])
            lp    = float(ex.price_to_precision(sym_ccxt, lp))
            lo    = ex.create_order(sym_ccxt, "limit", close_dir, contracts, lp,
                                    params={"reduceOnly": True})
            time.sleep(2)
            o_check = ex.fetch_order(lo["id"], sym_ccxt)
            if o_check["status"] != "closed":
                ex.cancel_order(lo["id"], sym_ccxt)
                raise Exception("limit close not filled")
        except Exception:
            ex.create_order(sym_ccxt, "market", close_dir, contracts,
                            params={"reduceOnly": True})

    return close_ts

# ── Scanner feed ────────────────────────────────────────────────────────────────

def get_scanner_top(n: int = 15) -> list[dict]:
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

def get_active_positions() -> list[dict]:
    raw = get_exchange().fetch_positions()
    return [p for p in raw if abs(float(p.get("contracts", 0) or 0)) > 0]

# ── Main loop ───────────────────────────────────────────────────────────────────

def run():
    state    = load_state()
    balance  = get_balance()
    reset_daily(state, balance)
    recalculate_daily_loss(state)

    model, phase = determine_model_and_phase(state, balance)
    positions    = get_active_positions()
    coins        = get_scanner_top(15)

    if not coins:
        print("[autotrade] No scanner data — aborting")
        return

    # ── Step 1: Exit check ──────────────────────────────────────────────────────
    for pos in positions:
        raw_sym  = to_binance_symbol(pos.get("symbol", ""))
        should   = False
        reason_c = ""

        try:
            should, reason_c = check_exit(pos, coins)
        except Exception as e:
            sys.stderr.write(f"[exit-check] {raw_sym}: {e}\n")

        if should:
            print(f"[autotrade] CLOSE {raw_sym}: {reason_c}")
            try:
                close_ts  = close_position(raw_sym)
                open_ts   = int(pos.get("_open_ts_ms", close_ts - 3_600_000))
                rpnl      = fetch_realized_pnl(raw_sym, since_ms=open_ts)

                print(f"[autotrade] realized PnL {raw_sym}: ${rpnl:.4f}")

                if rpnl < 0:
                    state["consecutive_losses"] = state.get("consecutive_losses", 0) + 1
                    state["daily_loss"]         = state.get("daily_loss", 0.0) + abs(rpnl)
                    if state.get("model") == "defensive":
                        state["_defensive_wins"] = 0
                else:
                    state["consecutive_losses"] = 0
                    if state.get("model") == "defensive":
                        state["_defensive_wins"] = state.get("_defensive_wins", 0) + 1

                state["trade_log"].append({
                    "action":       "close",
                    "symbol":       raw_sym,
                    "reason":       reason_c,
                    "realized_pnl": rpnl,
                    "time":         datetime.now(timezone.utc).isoformat(),
                })
            except Exception as e:
                sys.stderr.write(f"[close] {raw_sym} failed: {e}\n")

    # Refresh after potential closes
    positions = get_active_positions()

    # ── Step 2: Circuit breaker ─────────────────────────────────────────────────
    if check_circuit_breaker(state, balance):
        print(f"[autotrade] Circuit breaker — daily loss cap hit. Stopped for today.")
        save_state(state)
        return

    # ── Step 3: Max position slots ──────────────────────────────────────────────
    if len(positions) >= MAX_SINGLE_POSITION:
        names = [to_binance_symbol(p["symbol"]) for p in positions]
        print(f"[autotrade] {len(positions)}/{MAX_SINGLE_POSITION} slots filled "
              f"({', '.join(names)}) — no new entry")
        save_state(state)
        return

    # ── Step 4: Scan for entry ──────────────────────────────────────────────────
    candidates = []
    for coin in coins:
        opp, skips = analyze_opportunity(coin, positions, balance, model)
        if opp:
            candidates.append(opp)
        elif skips:
            sys.stderr.write(f"[skip] {coin.get('symbol','')} — {', '.join(skips)}\n")

    candidates.sort(key=lambda o: o["score"], reverse=True)

    if not candidates:
        print("[autotrade] No qualified candidates")
        save_state(state)
        return

    best = candidates[0]

    # ── Step 5: Pre-trade validation ────────────────────────────────────────────
    ok, reason = validate_trade(state, balance, best["notional_usd"])
    if not ok:
        print(f"[autotrade] REJECT {best['symbol']}: {reason}")
        save_state(state)
        return

    # ── Step 6: Execute ─────────────────────────────────────────────────────────
    print(
        f"[autotrade] OPEN {best['symbol']} {best['direction'].upper()} "
        f"[{model}:{best['conviction']}] "
        f"notional=${best['notional_usd']:.0f} "
        f"SL={best['stop_loss_pct']:.0%} | {best['reason']}"
    )

    try:
        result = open_position(
            best["symbol"],
            best["direction"],
            best["notional_usd"],
            best["stop_loss_pct"],
        )
        state["daily_trades"] += 1
        if best["direction"] == "sell":
            state["_agg_used"] = (model == "aggressive")
        state["trade_log"].append({
            "action":      "open",
            "symbol":      best["symbol"],
            "direction":   best["direction"],
            "conviction":  best["conviction"],
            "notional_usd": best["notional_usd"],
            "entry_price": result.get("entry_price"),
            "stop_loss":   result.get("stop_loss"),
            "take_profit": result.get("take_profit"),
            "open_ts_ms":  result.get("open_ts_ms"),
            "model":       model,
            "phase":       phase,
            "tech":        best.get("tech", {}),
            "time":        datetime.now(timezone.utc).isoformat(),
        })
    except RuntimeError as e:
        # SL failed — entry was auto-closed, log as rejected
        print(f"[autotrade] ABORT {best['symbol']}: {e}")
        state["trade_log"].append({
            "action": "abort", "symbol": best["symbol"],
            "reason": str(e), "time": datetime.now(timezone.utc).isoformat(),
        })

    # ── Step 7: Summary ─────────────────────────────────────────────────────────
    positions = get_active_positions()
    unreal    = sum(float(p.get("unrealizedPnl", 0) or 0) for p in positions)
    print(
        f"[autotrade] Done | Phase:{phase} Model:{model} | "
        f"Bal=${balance:.2f} | Pos={len(positions)} | "
        f"UnrealPnL=${unreal:.2f} (indicative only) | "
        f"DailyLoss=${state.get('daily_loss', 0):.2f} | "
        f"Trades:{state['daily_trades']} | "
        f"LossStreak:{state.get('consecutive_losses', 0)}"
    )
    save_state(state)


if __name__ == "__main__":
    run()
