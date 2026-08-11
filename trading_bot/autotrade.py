#!/usr/bin/env python3
"""
LONG ONLY — all opens are buy; short selling is disabled by design.
Binance Futures auto-trading bot — 200 USDT capital.
Risk management per the 200-USDT position sizing system.
Single-position focus, risk-based sizing, three-model switching.

Core formula: Nominal Position = Balance × margin_pct × Leverage
Position sizing: 5%-10% margin graded by conviction (STRONG 10%, MODERATE 7.5%, WEAK 5%).
Leverage: 5x-10x graded by conviction (STRONG 10x, MODERATE 8x, WEAK 5x).
LONG ONLY — short selling disabled.
"""

import hashlib, hmac, json, os, sys, time
from urllib.parse import urlencode
from datetime import datetime, timezone

import ccxt
import requests

# ── Config ─────────────────────────────────────────────────
API_KEY = "REMOVED_ROTATE_KEY"
API_SECRET = "REMOVED_ROTATE_SECRET"

WORKDIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(WORKDIR, "state.json")
SCANNER_URL = "http://localhost:8080/api/latest"

# ── Risk Models (per PDF) ─────────────────────────────────
# Defensive: 1% risk, 2% daily loss cap → 4 USDT
# Balanced:  2% risk, 5% daily loss cap → 10 USDT  (default)
# Aggressive: 3-5% risk, any loss → back to balanced

RISK_MODELS = {
    "defensive": {"risk_pct": 0.01, "daily_loss_cap": 0.02, "max_trades": 3,
                  "desc": "1% risk, 2% daily cap, max 3 trades/day"},
    "balanced":  {"risk_pct": 0.02, "daily_loss_cap": 0.05, "max_trades": 3,
                  "desc": "2% risk, 5% daily cap, max 3 trades/day"},
    "aggressive":{"risk_pct": 0.03, "daily_loss_cap": 0.08, "max_trades": 1,
                  "desc": "3% per trade, 8% daily cap — precision sniper"},
}

LEVERAGE_MAP = {"STRONG": 10, "MODERATE": 8, "WEAK": 5}  # conviction-graded leverage 5x-10x
MAX_SINGLE_POSITION = 3     # max 3 concurrent positions
MIN_SCORE = 45           # minimum scanner score to consider
# LONG ONLY — all positions are long; short direction is disabled.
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

# ── Leverage Selection ────────────────────────────────────
def get_leverage(conviction="WEAK"):
    """Return leverage multiplier based on conviction: STRONG=10x, MODERATE=8x, WEAK=5x."""
    return LEVERAGE_MAP.get(conviction, 5)

# ── Position Sizing (the core formula) ────────────────────
def calculate_position_size(balance, conviction="WEAK"):
    """
    Position sizing: 5%-10% margin of balance, graded by signal conviction.
    10x leverage → nominal = balance × margin_pct × 10
    STRONG=10%, MODERATE=7.5%, WEAK=5%
    """
    conviction_map = {"STRONG": 0.10, "MODERATE": 0.075, "WEAK": 0.05}
    margin_pct = conviction_map.get(conviction, 0.05)
    nominal = balance * margin_pct * get_leverage(conviction)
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

    # Fee check: ensure round-trip fees don't exceed 0.5% of nominal
    fee_roundtrip = nominal_size * (FEES_TAKER + FEES_TAKER)
    if fee_roundtrip > nominal_size * 0.005:
        return False, f"fees (${fee_roundtrip:.2f}) > 0.5% of nominal (${nominal_size:.2f})"

    return True, "ok"

# ── Executor ───────────────────────────────────────────────
def get_active_positions():
    raw = get_exchange().fetch_positions()
    return [p for p in raw if float(p.get("contracts", 0)) > 0]

def get_balance():
    b = get_exchange().fetch_balance()
    return b.get("USDT", {}).get("free", 0) or 0

def signed_algo_request(method, path, params):
    """Signed GET/DELETE for Binance Futures Algo Order API."""
    ts = int(time.time() * 1000)
    params = dict(params, timestamp=ts)
    query = urlencode(sorted(params.items()))
    signature = hmac.new(API_SECRET.encode(), query.encode(),
                         hashlib.sha256).hexdigest()
    url = f"https://fapi.binance.com/fapi/v1/{path}?{query}&signature={signature}"
    headers = {"X-MBX-APIKEY": API_KEY}
    if method == "GET":
        r = requests.get(url, headers=headers, timeout=10)
    elif method == "DELETE":
        r = requests.delete(url, headers=headers, timeout=10)
    else:
        raise ValueError(f"Unsupported algo request method: {method}")
    r.raise_for_status()
    return r.json()

def list_open_algo_orders(symbol=None):
    params = {"algoType": "CONDITIONAL"}
    if symbol:
        params["symbol"] = symbol
    return signed_algo_request("GET", "openAlgoOrders", params)

def cancel_algo_order(algo_id):
    return signed_algo_request("DELETE", "algoOrder", {"algoId": algo_id})

def is_close_position_conflict(err):
    text = str(err).lower()
    return "code=-4130" in text or (
        "open stop or take profit order" in text and "closeposition" in text
    )

def open_close_position_orders(symbol, side, order_types):
    try:
        orders = list_open_algo_orders(symbol)
    except Exception as e:
        sys.stderr.write(f"Algo order lookup failed for {symbol}: {e}\n")
        return []
    normalized_types = {t.upper() for t in order_types}
    matches = []
    for order in orders or []:
        if str(order.get("symbol", "")).upper() != symbol.upper():
            continue
        if str(order.get("side", "")).upper() != side.upper():
            continue
        if str(order.get("orderType", "")).upper() not in normalized_types:
            continue
        close_position = order.get("closePosition")
        if isinstance(close_position, str):
            close_position = close_position.lower() == "true"
        if close_position:
            matches.append(order)
    return matches

def cancel_open_close_position_orders(symbol, side, order_types):
    for order in open_close_position_orders(symbol, side, order_types):
        algo_id = order.get("algoId")
        try:
            cancel_algo_order(algo_id)
            sys.stderr.write(
                f"Cancelled stale {order.get('orderType')} {symbol} algoId={algo_id}\n"
            )
        except Exception as e:
            sys.stderr.write(
                f"Cancel stale {order.get('orderType')} {symbol} failed: {e}\n"
            )

def place_algo_order(symbol, side, order_type, trigger_price, position_side="BOTH"):
    """Place a conditional STOP_MARKET/TAKE_PROFIT_MARKET via Binance Algo Order API."""
    ts = int(time.time() * 1000)
    params = {
        "algoType": "CONDITIONAL",
        "symbol": symbol,
        "side": side.upper(),
        "positionSide": position_side.upper(),
        "type": order_type,
        "triggerPrice": f"{trigger_price:.8f}",
        "workingType": "CONTRACT_PRICE",
        "closePosition": "true",
        "clientAlgoId": f"at_{ts}_{order_type[0]}",
        "timestamp": ts,
    }
    query = urlencode(sorted(params.items()))
    signature = hmac.new(API_SECRET.encode(), query.encode(),
                         hashlib.sha256).hexdigest()
    body = query + "&signature=" + signature
    try:
        r = requests.post("https://fapi.binance.com/fapi/v1/algoOrder",
                          data=body,
                          headers={"X-MBX-APIKEY": API_KEY,
                                   "Content-Type": "application/x-www-form-urlencoded"},
                          timeout=10)
        r.raise_for_status()
    except requests.HTTPError:
        raise RuntimeError(f"{order_type} {symbol}: {r.status_code} {r.text}") from None
    return r.json()

def current_position_side(ex, sym):
    try:
        for p in ex.fetch_positions([sym]):
            if abs(float(p.get("contracts", 0))) > 0:
                return (p.get("info") or {}).get("positionSide") or "BOTH"
    except:
        pass
    return "BOTH"

def open_position(symbol, side, nominal_usd, stop_loss_pct, leverage=10, take_profit_pct=0.15):
    """Open position using limit order (Maker) when possible."""
    sym = symbol.replace("/USDT:USDT", "").replace("USDT", "/USDT:USDT")
    ex = get_exchange()

    # Set conviction-graded leverage (5x-10x)
    try:
        ex.set_leverage(leverage, sym)
    except:
        pass

    t = ex.fetch_ticker(sym)
    price = float(t["last"])
    amount = nominal_usd / price
    amount = ex.amount_to_precision(sym, amount)
    # Ensure min notional ($5 for Binance)
    if float(amount) * price < 5:
        amount = str(float(amount) + 1) if float(amount) > 0 else "1.0"

    # Market order (reliable execution)
    order = ex.create_order(sym, "market", side, float(amount))

    exec_price = float(order.get("average", price) or price)
    cost = float(order.get("cost", 0) or 0)
    pos_side = current_position_side(ex, sym)
    protect_side = "sell" if side == "buy" else "buy"
    api_sym = ex.market(sym)["id"]  # e.g. GUAUSDT (no /USDT:USDT for Algo API)

    # Exchange-side protection: stop loss + take profit
    sl_price = exec_price * (1 - stop_loss_pct) if side == "buy" else exec_price * (1 + stop_loss_pct)
    tp_price = exec_price * (1 + take_profit_pct) if side == "buy" else exec_price * (1 - take_profit_pct)
    sl_price = float(ex.price_to_precision(sym, sl_price))
    tp_price = float(ex.price_to_precision(sym, tp_price))

    sl_algo = None
    for attempt in (1, 2):
        try:
            sl_algo = place_algo_order(api_sym, protect_side, "STOP_MARKET", sl_price, pos_side)
            break
        except Exception as e:
            sys.stderr.write(f"SL algo attempt {attempt} failed: {e}\n")
            if is_close_position_conflict(e):
                cancel_open_close_position_orders(
                    api_sym, protect_side, ("STOP_MARKET", "STOP"))
            if attempt == 2:
                existing = open_close_position_orders(
                    api_sym, protect_side, ("STOP_MARKET", "STOP"))
                if existing:
                    sl_algo = existing[-1]
                    sys.stderr.write(
                        f"Reusing existing closePosition STOP algoId={sl_algo.get('algoId')}\n")
                    break
            time.sleep(2)
    if sl_algo is None:
        close_position(symbol)
        raise RuntimeError(f"STOP_LOSS FAILED for {symbol}, position closed for safety")

    tp_algo = None
    for attempt in (1, 2):
        try:
            tp_algo = place_algo_order(api_sym, protect_side, "TAKE_PROFIT_MARKET", tp_price, pos_side)
            break
        except Exception as e:
            sys.stderr.write(f"TP algo attempt {attempt} failed: {e}\n")
            if is_close_position_conflict(e):
                cancel_open_close_position_orders(
                    api_sym, protect_side, ("TAKE_PROFIT_MARKET", "TAKE_PROFIT"))
            if attempt == 2:
                existing = open_close_position_orders(
                    api_sym, protect_side, ("TAKE_PROFIT_MARKET", "TAKE_PROFIT"))
                if existing:
                    tp_algo = existing[-1]
                    sys.stderr.write(
                        f"Reusing existing closePosition TAKE_PROFIT algoId={tp_algo.get('algoId')}\n")
                    break
            time.sleep(2)
    if tp_algo is None:
        sys.stderr.write(f"TAKE_PROFIT FAILED for {symbol} — stop loss remains active\n")

    return {"symbol": symbol, "side": side, "price": exec_price,
            "nominal_usd": cost, "stop_loss": sl_price, "take_profit": tp_price,
            "sl_algo_id": sl_algo.get("algoId") if sl_algo else None,
            "tp_algo_id": tp_algo.get("algoId") if tp_algo else None,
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
                ex.create_order(symbol, "limit", side, contracts, float(lp), {"reduceOnly": True})
                time.sleep(3)
                # Check and cancel if not filled
                ps2 = ex.fetch_positions([symbol])
                for p2 in ps2:
                    if abs(float(p2.get("contracts", 0))) > 0:
                        ex.create_order(symbol, "market", side, contracts,
                                       {"reduceOnly": True})
            except:
                ex.create_order(symbol, "market", side, contracts,
                               params={})
    return True

# ── Strategy ───────────────────────────────────────────────
def get_scanner_top(n=15):
    """Get top N coins from scanner. Try live API first, fall back to cached file."""
    cache_path = os.path.join(os.path.dirname(WORKDIR), "scan_result.json")
    try:
        r = requests.get(SCANNER_URL, timeout=10)
        data = r.json()
        if isinstance(data, dict) and "data" in data:
            return data["data"][:n]
        elif isinstance(data, list):
            return data[:n]
    except:
        pass
    # Fallback: read cached scan_result.json
    try:
        if os.path.exists(cache_path):
            with open(cache_path) as f:
                data = json.load(f)
            if isinstance(data, list):
                return data[:n]
    except:
        pass
    return []


# ── Technical indicators (EMA, ADX, ATR on 1h candles) ─────
_tech_cache = {}

def _ema(data, period):
    """Exponential moving average."""
    k = 2 / (period + 1)
    result = [data[0]]
    for x in data[1:]:
        result.append(x * k + result[-1] * (1 - k))
    return result

def _true_range(high, low, prev_close):
    return max(high - low, abs(high - prev_close), abs(low - prev_close))

def get_symbol_technicals(symbol):
    """Fetch 1h OHLCV and compute EMA50, ADX(14), ATR(14). Returns dict or None."""
    global _tech_cache
    if symbol in _tech_cache:
        return _tech_cache[symbol]

    try:
        sym_ccxt = symbol.replace("USDT", "/USDT:USDT")
        ex = get_exchange()
        ohlcv = ex.fetch_ohlcv(sym_ccxt, "1h", limit=100)
        if len(ohlcv) < 60:
            return None

        closes = [c[4] for c in ohlcv]
        highs  = [c[2] for c in ohlcv]
        lows   = [c[3] for c in ohlcv]

        # EMA50
        ema50 = _ema(closes, 50)[-1]
        current = closes[-1]

        # ATR(14)
        trs = []
        for i in range(1, len(ohlcv)):
            prev_close = closes[i-1]
            trs.append(_true_range(highs[i], lows[i], prev_close))
        atr14 = _ema(trs, 14)[-1]

        # ADX(14)
        plus_dm = []
        minus_dm = []
        for i in range(1, len(ohlcv)):
            up = highs[i] - highs[i-1]
            down = lows[i-1] - lows[i]
            plus_dm.append(up if up > down and up > 0 else 0)
            minus_dm.append(down if down > up and down > 0 else 0)

        atr_series = _ema(trs, 14)
        adx_period = 14
        plus_di = [0] * (adx_period - 1)
        minus_di = [0] * (adx_period - 1)
        dxs = []

        for i in range(adx_period - 1, len(trs)):
            pdm_smooth = _ema(plus_dm[:i+1], adx_period)[-1]
            mdm_smooth = _ema(minus_dm[:i+1], adx_period)[-1]
            atr_val = atr_series[i]
            pdi = (pdm_smooth / atr_val * 100) if atr_val > 0 else 0
            mdi = (mdm_smooth / atr_val * 100) if atr_val > 0 else 0
            denom = pdi + mdi
            dx = (abs(pdi - mdi) / denom * 100) if denom > 0 else 0
            dxs.append(dx)

        adx14 = _ema(dxs, adx_period)[-1] if dxs else 0

        raw_sl = (2 * atr14) / current if current > 0 else 0.10
        raw_tp = (4 * atr14) / current if current > 0 else 0.15
        result = {
            "ema50": ema50, "current": current,
            "atr14": atr14, "adx14": round(adx14, 1),
            "stop_loss_pct": round(max(raw_sl, 0.05), 4),
            "take_profit_pct": round(max(raw_tp, 0.08), 4),
        }
        _tech_cache[symbol] = result
        return result
    except Exception:
        return None

def analyze_opportunity(coin, positions, balance, model, state=None):
    """Signal analysis → direction + conviction-graded position size."""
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

    # ── Precision-entry technical filters (crypto-precision-entry skill) ──
    tech = get_symbol_technicals(coin["symbol"])
    if tech is None:
        return None, ["no technical data"]
    if tech["adx14"] < 20:
        return None, [f"ADX {tech['adx14']:.0f} < 20 — ranging market"]
    if tech["current"] < tech["ema50"]:
        return None, [f"price < EMA50 — downtrend, long only"]
    stop_pct = max(tech["stop_loss_pct"], 0.05)  # floor 5% SL
    # ──────────────────────────────────────────────────────────────

    held = [p["symbol"].replace("/USDT:USDT","") for p in positions]
    if coin["symbol"] in held: return None, ["already held"]

    # Same coin already traded today — enforce "different coins" rule
    if state:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        for entry in state.get("trade_log", []):
            if entry.get("action") == "open" and entry.get("symbol") == coin["symbol"]:
                entry_day = entry.get("time", "")[:10]
                if entry_day == today:
                    return None, [f"{coin['symbol']} already opened today"]

    # Signal grading with conviction → position size
    if oi_mc > 1000 and funding < -0.003 and ls < 1.5:
        conviction = "STRONG"
        reason = f"squeeze: OI/MC={oi_mc:.0f}% fund={funding:.2%} L/S={ls:.2f}"
    elif oi_mc > 1000 and ls > 4 and -5 < chg24 < 5:
        conviction = "MODERATE"
        reason = f"compression: OI/MC={oi_mc:.0f}% L/S={ls:.1f}"
    elif score > 55 and oi_mc > 500:
        conviction = "WEAK"
        reason = f"bias: score={score} OI/MC={oi_mc:.0f}%"
    elif score > 50 and mc > 5_000_000:
        conviction = "WEAK"
        reason = f"safe: MC=${mc/1e6:.1f}M"
    else:
        return None, ["no signal"]

    nominal = calculate_position_size(balance, conviction)
    leverage = get_leverage(conviction)

    tp_pct = tech.get("take_profit_pct", 0.15)

    return {
        "symbol": coin["symbol"], "direction": "buy", "conviction": conviction,
        "nominal_usd": nominal, "stop_loss_pct": stop_pct,
        "take_profit_pct": tp_pct, "leverage": leverage,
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
        opp, skips = analyze_opportunity(coin, positions, balance, model, state)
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
          f"${best['nominal_usd']:.0f} nom {best.get('leverage',10)}x | SL={best['stop_loss_pct']:.1%} TP={best.get('take_profit_pct',0.15):.0%} | {best['reason']}")
    result = open_position(best["symbol"], "buy", best["nominal_usd"], best["stop_loss_pct"], best.get("leverage", 10), best.get("take_profit_pct", 0.15))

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
