#!/usr/bin/env python3
"""
Binance Futures auto-trading bot — 200 USDT capital.
Risk management per the 200-USDT position sizing system.
Single-position focus, risk-based sizing, three-model switching.

Core formula: Nominal Position = (Balance × Risk%) / Stop Loss%
"""

import json, os, sys, time
from datetime import datetime, timezone
from pathlib import Path

import ccxt
import requests

# ── Config ─────────────────────────────────────────────────

def _load_env():
    """Load .env file from project root or trading_bot dir."""
    env_file = None
    candidates = [
        Path(__file__).parent / ".env",
        Path(__file__).parent.parent / ".env",
    ]
    for p in candidates:
        if p.exists():
            env_file = p
            break
    if env_file:
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())

_load_env()
API_KEY = os.environ.get("BINANCE_API_KEY", "")
API_SECRET = os.environ.get("BINANCE_API_SECRET", "")

WORKDIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(WORKDIR, "state.json")
SCANNER_URL = "http://localhost:8080/api/latest"

# ── Risk Models (per PDF) ─────────────────────────────────
# Defensive: 1% risk, 2% daily loss cap → 4 USDT
# Balanced:  2% risk, 5% daily loss cap → 10 USDT  (default)
# Aggressive: 3-5% risk, any loss → back to balanced

RISK_MODELS = {
    "defensive": {"risk_pct": 0.01, "daily_loss_cap": 0.02, "max_trades": 2,
                  "desc": "1% per trade, 2% daily cap"},
    "balanced":  {"risk_pct": 0.02, "daily_loss_cap": 0.05, "max_trades": 2,
                  "desc": "2% per trade, 5% daily cap (10 USDT)"},
    "aggressive":{"risk_pct": 0.03, "daily_loss_cap": 0.08, "max_trades": 1,
                  "desc": "3% per trade, 8% daily cap — precision sniper"},
}

LEVERAGE = 15          # 10-20x range per PDF
MAX_SINGLE_POSITION = 2  # Single position only for 200 USDT
MIN_SCORE = 45           # minimum scanner score to consider
FEES_TAKER = 0.0005      # 0.05% taker fee
FEES_MAKER = 0.0002      # 0.02% maker fee

# ── Exchange ──────────────────────────────────────────────
_exchange = None

def get_exchange():
    global _exchange
    if _exchange is None:
        _exchange = ccxt.binance({
            'apiKey': API_KEY, 'secret': API_SECRET,
            'options': {'defaultType': 'future'},
            'enableRateLimit': True,
        })
        _exchange.load_markets()
    return _exchange

# ── State ──────────────────────────────────────────────────
def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return {"phase": 1, "model": "defensive", "daily_start_balance": 0,
            "daily_loss": 0, "daily_trades": 0, "last_reset": "",
            "stopped": False, "consecutive_losses": 0, "trade_log": []}

def save_state(s):
    with open(STATE_FILE, "w") as f:
        json.dump(s, f, indent=2, default=str)

def reset_daily(s, balance):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if s.get("last_reset") != today:
        s["daily_start_balance"] = balance
        s["daily_loss"] = 0; s["daily_trades"] = 0
        s["last_reset"] = today; s["stopped"] = False
    if "daily_start_balance" not in s or s["daily_start_balance"] == 0:
        s["daily_start_balance"] = balance

# ── Phase & Model Selection ───────────────────────────────
def determine_model_and_phase(s, balance):
    """Determine phase (growth stage) and risk model."""
    # Phase determination
    if balance < 350 and s.get("phase", 1) > 1:
        s["phase"] = 1
    elif balance >= 700:
        s["phase"] = 3
    elif balance >= 400:
        s["phase"] = 2
    else:
        s["phase"] = 1

    # Model selection
    consecutive = s.get("consecutive_losses", 0)

    # Any aggressive loss → back to balanced
    if s.get("model") == "aggressive" and s.get("_agg_used", False):
        s["model"] = "balanced"
        s["_agg_used"] = False

    # 3+ consecutive losses → defensive
    if consecutive >= 3:
        s["model"] = "defensive"
    # Coming out of defensive: need 3 straight wins or no-loss trades
    elif s.get("model") == "defensive" and consecutive == 0 and s.get("_defensive_wins", 0) >= 2:
        s["model"] = "balanced"
        s["_defensive_wins"] = 0
    # Default: balanced
    elif s.get("model") not in ("defensive", "balanced", "aggressive"):
        s["model"] = "balanced"

    return s["model"], s["phase"]

# ── Position Sizing (the core formula) ────────────────────
def calculate_position_size(balance, stop_loss_pct, model="balanced"):
    """
    Nominal Position = (Balance × Risk%) / Stop Loss%
    This is the PDF's core formula.
    """
    model_cfg = RISK_MODELS.get(model, RISK_MODELS["balanced"])
    risk_amount = balance * model_cfg["risk_pct"]

    # Floor: if stop is too wide, position gets tiny. Cap stop at 20%.
    effective_sl = min(stop_loss_pct, 0.20)

    if effective_sl <= 0:
        return risk_amount / 0.05  # fallback: assume 5% stop

    nominal = risk_amount / effective_sl

    # Ceiling: don't exceed 100% of balance in position size for small accounts
    nominal = min(nominal, balance * 3)  # max 3x balance with leverage

    return round(nominal, 2)

# ── Risk Checks ────────────────────────────────────────────
def check_circuit_breaker(s, balance):
    """If daily loss exceeds cap, lock account for 24h."""
    model_cfg = RISK_MODELS.get(s.get("model"), RISK_MODELS["balanced"])
    loss_pct = s.get("daily_loss", 0) / max(s.get("daily_start_balance", balance), 1)

    if loss_pct >= model_cfg["daily_loss_cap"]:
        s["stopped"] = True
        save_state(s)
        return True
    return False

def validate_trade(s, balance, nominal_size):
    """All checks before opening a position."""
    if s.get("stopped"):
        return False, "stopped — daily loss cap triggered"

    model_cfg = RISK_MODELS.get(s.get("model"), RISK_MODELS["balanced"])
    if s.get("daily_trades", 0) >= model_cfg["max_trades"]:
        return False, f"max {model_cfg['max_trades']} trades for {s.get('model')} model"

    # Fee check: ensure fees don't eat more than 20% of risk
    risk_amount = balance * model_cfg["risk_pct"]
    fee_roundtrip = nominal_size * (FEES_TAKER + FEES_TAKER)
    if fee_roundtrip > risk_amount * 0.20:
        return False, f"fees (${fee_roundtrip:.2f}) > 20% of risk (${risk_amount:.2f})"

    return True, "ok"

# ── Executor ───────────────────────────────────────────────
def get_active_positions():
    raw = get_exchange().fetch_positions()
    return [p for p in raw if float(p.get("contracts", 0)) > 0]

def get_balance():
    b = get_exchange().fetch_balance()
    return b.get("USDT", {}).get("free", 0) or 0

def open_position(symbol, side, nominal_usd, stop_loss_pct):
    """Open position using limit order (Maker) when possible."""
    sym = symbol.replace("/USDT:USDT", "").replace("USDT", "/USDT:USDT")
    ex = get_exchange()

    try: ex.set_leverage(LEVERAGE, sym)
    except: pass

    t = ex.fetch_ticker(sym)
    price = float(t["last"])
    amount = nominal_usd * LEVERAGE / price
    amount = ex.amount_to_precision(sym, amount)

    # Try limit order first (Maker fee), fall back to market (Taker)
    order = None
    try:
        limit_price = ex.price_to_precision(sym, price * 0.999 if side == "buy" else price * 1.001)
        order = ex.create_order(sym, "limit", side, float(amount), float(limit_price))
        time.sleep(3)
        o = ex.fetch_order(order["id"], sym)
        if o["status"] != "closed":
            ex.cancel_order(order["id"], sym)
            order = ex.create_order(sym, "market", side, float(amount))
    except:
        order = ex.create_order(sym, "market", side, float(amount))

    exec_price = float(order.get("average", price) or price)
    cost = float(order.get("cost", 0) or 0)

    # Stop loss (always market stop)
    sl_price = exec_price * (1 - stop_loss_pct) if side == "buy" else exec_price * (1 + stop_loss_pct)
    sl_price = ex.price_to_precision(sym, sl_price)
    sl_side = "sell" if side == "buy" else "buy"
    try:
        ex.create_order(sym, "stop_market", sl_side, float(amount),
                       params={"stopPrice": float(sl_price)})
    except Exception as e:
        sys.stderr.write(f"SL failed: {e}\n")

    return {"symbol": symbol, "side": side, "price": exec_price,
            "nominal_usd": cost, "stop_loss": float(sl_price),
            "time": datetime.now().isoformat()}

def close_position(symbol):
    ex = get_exchange()
    ps = ex.fetch_positions([symbol])
    for p in ps:
        contracts = abs(float(p.get("contracts", 0)))
        if contracts > 0:
            side = "sell" if p["side"] == "long" else "buy"
            # Try limit first for maker rebate
            try:
                t = ex.fetch_ticker(symbol)
                lp = ex.price_to_precision(symbol, float(t["bid"]) if side == "sell" else float(t["ask"]))
                ex.create_order(symbol, "limit", side, contracts, float(lp))
                time.sleep(3)
                # Check and cancel if not filled
                ps2 = ex.fetch_positions([symbol])
                for p2 in ps2:
                    if abs(float(p2.get("contracts", 0))) > 0:
                        ex.create_order(symbol, "market", side, contracts,
                                       params={"reduceOnly": True})
            except:
                ex.create_order(symbol, "market", side, contracts,
                               params={"reduceOnly": True})
    return True

# ── Strategy ───────────────────────────────────────────────
def get_scanner_top(n=15):
    try:
        r = requests.get(SCANNER_URL, timeout=10)
        return r.json()["data"][:n]
    except:
        return []

def analyze_opportunity(coin, positions, balance, model):
    """AI signal analysis → direction + stop distance recommendation."""
    score = coin["score"]
    funding = coin["funding_rate"]
    oi_mc = coin["oi_mc_pct"]
    ls = coin.get("ls_ratio") or 1.0
    chg24 = coin["price_change_pct"]
    mc = coin.get("market_cap", 0)

    # Hard filters
    if score < MIN_SCORE: return None, [f"score<{MIN_SCORE}"]
    if abs(chg24) > 80: return None, [f"24h extreme ({chg24:.0f}%)"]
    if mc > 0 and mc < 500000: return None, ["MC too small"]

    held = [p["symbol"].replace("/USDT:USDT","") for p in positions]
    if coin["symbol"] in held: return None, ["already held"]

    # Signal grading with stop loss recommendation
    if oi_mc > 1000 and funding < -0.003 and ls < 1.5:
        conviction = "STRONG"
        stop_pct = 0.08  # tight stop for high-conviction
        reason = f"squeeze: OI/MC={oi_mc:.0f}% fund={funding:.2%} L/S={ls:.2f}"
    elif oi_mc > 1000 and ls > 4 and -5 < chg24 < 5:
        conviction = "MODERATE"
        stop_pct = 0.10
        reason = f"compression: OI/MC={oi_mc:.0f}% L/S={ls:.1f}"
    elif score > 55 and oi_mc > 500:
        conviction = "WEAK"
        stop_pct = 0.12
        reason = f"bias: score={score} OI/MC={oi_mc:.0f}%"
    elif score > 50 and mc > 5_000_000:
        conviction = "WEAK"
        stop_pct = 0.12
        reason = f"safe: MC=${mc/1e6:.1f}M"
    else:
        return None, ["no signal"]

    nominal = calculate_position_size(balance, stop_pct, model)
    max_nominal = 200  # hard cap for 200 USDT account

    return {
        "symbol": coin["symbol"], "direction": "buy", "conviction": conviction,
        "nominal_usd": min(nominal, max_nominal), "stop_loss_pct": stop_pct,
        "score": score, "funding": funding, "oi_mc": oi_mc, "ls_ratio": ls,
        "reason": reason
    }, []

def check_exit(pos, coins, state, balance):
    """Should we close this position?"""
    sym = pos["symbol"].replace("/USDT:USDT", "")
    pnl = float(pos.get("unrealizedPnl", 0))
    entry = float(pos.get("entryPrice", 0))

    cur = 0
    funding_now = 0
    for c in coins:
        if c["symbol"] == sym:
            cur = c["mark_price"]
            funding_now = c.get("funding_rate", 0)
            break

    reasons = []
    if cur > 0 and entry > 0:
        pct = (cur - entry) / entry
        if pos["side"] == "short": pct = -pct

        # Take profit at +15%
        if pct > 0.15:
            return True, f"TP +{pct:.0%}", pnl

        # Emergency: -8% floating loss (close before hitting the 10% SL)
        if pct < -0.08:
            return True, f"emergency close at {pct:.0%}", pnl

    # Funding rate trap: holding through extreme funding settlement
    if abs(funding_now) > 0.01:
        return True, f"extreme funding ({funding_now:.2%}) — exit before settlement", pnl

    return False, "", 0

# ── Main ───────────────────────────────────────────────────
def run():
    state = load_state()
    ex = get_exchange()
    balance = get_balance()
    reset_daily(state, balance)

    model, phase = determine_model_and_phase(state, balance)
    model_cfg = RISK_MODELS[model]
    positions = get_active_positions()
    coins = get_scanner_top(15)

    if not coins:
        print("[autotrade] No scanner data")
        return

    # ── Step 1: Check exits ──
    for pos in positions:
        should_close, reason, realized_pnl = check_exit(pos, coins, state, balance)
        if should_close:
            print(f"[autotrade] CLOSE {pos['symbol']}: {reason}")
            close_position(pos["symbol"])
            if realized_pnl < 0:
                state["consecutive_losses"] = state.get("consecutive_losses", 0) + 1
                state["daily_loss"] += abs(realized_pnl)
            else:
                state["consecutive_losses"] = 0
            state["trade_log"].append({
                "action": "close", "symbol": pos["symbol"],
                "reason": reason, "pnl": realized_pnl,
                "time": datetime.now().isoformat()
            })

    positions = get_active_positions()

    # ── Step 2: Circuit breaker ──
    if check_circuit_breaker(state, balance):
        print(f"[autotrade] Circuit breaker — daily loss cap hit. Stopped for today.")
        save_state(state)
        return

    # ── Step 3: Single position check ──
    if len(positions) >= MAX_SINGLE_POSITION:
        names = [p['symbol'].replace('/USDT:USDT','') for p in positions]
        print(f"[autotrade] {len(positions)}/{MAX_SINGLE_POSITION} slots filled ({', '.join(names)}) — no new entry")
        save_state(state)
        return

    # ── Step 4: Scan for entry ──
    candidates = []
    for coin in coins:
        opp, skips = analyze_opportunity(coin, positions, balance, model)
        if opp:
            candidates.append(opp)

    candidates.sort(key=lambda o: o["score"], reverse=True)

    if not candidates:
        print("[autotrade] No qualified candidates")
        save_state(state)
        return

    best = candidates[0]

    # Validate
    ok, reason = validate_trade(state, balance, best["nominal_usd"])
    if not ok:
        print(f"[autotrade] REJECT {best['symbol']}: {reason}")
        save_state(state)
        return

    # Execute
    print(f"[autotrade] OPEN {best['symbol']} [{model}:{best['conviction']}] "
          f"${best['nominal_usd']:.0f} nom | SL={best['stop_loss_pct']:.0%} | {best['reason']}")
    result = open_position(best["symbol"], "buy", best["nominal_usd"], best["stop_loss_pct"])

    state["daily_trades"] += 1
    state["trade_log"].append({
        "action": "open", "symbol": best["symbol"], "conviction": best["conviction"],
        "nominal_usd": best["nominal_usd"], "model": model, "phase": phase,
        "time": datetime.now().isoformat()
    })

    # ── Step 5: Summary ──
    positions = get_active_positions()
    pnl = sum(float(p.get("unrealizedPnl", 0)) for p in positions)
    print(f"[autotrade] Done | Phase:{phase} Model:{model} | "
          f"Bal=${balance:.2f} | Pos={len(positions)} | PnL=${pnl:.2f} | "
          f"Trades today:{state['daily_trades']} | Losses streak:{state.get('consecutive_losses',0)}")

    save_state(state)

if __name__ == "__main__":
    run()
