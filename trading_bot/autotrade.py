#!/usr/bin/env python3
"""
STRICT TWO-WAY — longs are primary; shorts allowed only in C-state positive-funding exhaustion.
Binance Futures auto-trading bot — 200 USDT capital.
Risk management per the 200-USDT position sizing system.
Single-position focus, risk-based sizing, three-model switching.

Core formula: Nominal Position = Balance × risk_per_trade / stop_loss_pct.
Risk is capped at 0.5% of balance per trade; conviction only adjusts leverage.
SHORT ONLY IN C — market_state C + positive funding extreme.
"""

import hashlib, hmac, json, math, os, re, subprocess, sys, time
from pathlib import Path
from urllib.parse import urlencode
from datetime import datetime, timezone

import ccxt
import requests

try:
    import fcntl
except ImportError:
    fcntl = None

# ── Config ─────────────────────────────────────────────────
def _load_env():
    """Load .env from the trading_bot dir or project root."""
    env_file = None
    for p in (Path(__file__).parent / ".env", Path(__file__).parent.parent / ".env"):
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
STATE_LOCK_FILE = STATE_FILE + ".lock"
SCANNER_URL = "http://localhost:8080/api/latest"
SCANNER_CACHE = "/private/tmp/funding-rate-scanner/scan_result.json"
ORDER_BOOK_LIMIT = 100
ORDER_BOOK_CACHE_TTL = 10
QQMAIL_SENDER = "/Users/lizhiyuan/Documents/ChatGPT/交易脚本/qqmail_sender.py"
RETRY_ATTEMPTS = 3
RETRY_BASE_DELAY = 1.0

# ── Risk Models (per PDF) ─────────────────────────────────
# Defensive: 1% risk, 2% daily loss cap → 4 USDT
# Balanced:  2% risk, 5% daily loss cap → 10 USDT  (default)
# Aggressive: 3-5% risk, any loss → back to balanced

RISK_MODELS = {
    "defensive": {"risk_pct": 0.01, "daily_loss_cap": 0.02,
                  "desc": "1% risk, 2% daily cap"},
    "balanced":  {"risk_pct": 0.02, "daily_loss_cap": 0.05,
                  "desc": "2% risk, 5% daily cap"},
    "aggressive":{"risk_pct": 0.03, "daily_loss_cap": 0.08,
                  "desc": "3% per trade, 8% daily cap — precision sniper"},
}

LEVERAGE_MAP = {"STRONG": 10, "MODERATE": 8, "WEAK": 5}  # conviction-graded leverage 5x-10x
MAX_LEVERAGE = 20
LIQUIDATION_SAFETY = 0.9
MAX_SINGLE_POSITION = 6     # max 6 concurrent positions
MIN_SCORE = 45           # minimum scanner score to consider
FR_POS_EXTREME = 0.003   # positive funding extreme required for C-state shorts
MAX_STOP_LOSS_PCT = 0.20 # hard cap for ATR stop loss
MAX_TAKE_PROFIT_PCT = 0.40 # hard cap for ATR take profit
MAX_RAW_ATR_STOP = 0.25   # reject coins whose 2x ATR stop would exceed 25%
MIN_VOLUME_24H = 1_000_000 # reject thin/illiquid markets
MAX_TOTAL_NOTIONAL_MULT = 3    # total open notional cap: 3x balance
MAX_SAME_DIRECTION_MULT = 2    # same-direction notional cap: 2x balance
SLIPPAGE_PCT = 0.001       # conservative 0.1% slippage for backtest fills
TARGET_PORTFOLIO_RISK = 0.06  # combined stop-loss risk target as fraction of balance
MIN_DEPTH_MULT = 0.25      # require 0.5% depth to cover at least 25% of nominal
MAX_CORRELATION = 0.85     # reject candidate too correlated with an open position
CORRELATION_WINDOW = 24    # hourly returns used for correlation
EXIT_SCORE_DROP = 10.0     # close when scanner score drops this much from entry
EXIT_MIN_SCORE = 40.0      # ordinary-position absolute exit floor
BLUE_CHIP_MIN_EXIT_SCORE = 35.0  # lower absolute floor for low-score blue-chip entries
EXIT_ADVERSE_FUNDING_PCT = 0.01  # close when funding turns adverse beyond this
# SHORT ONLY IN C: market_state C + positive funding extreme; A/B/D/N remain long-only or blocked.
FEES_TAKER = 0.0005      # 0.05% taker fee
FEES_MAKER = 0.0002      # 0.02% maker fee

# ── Exchange ──────────────────────────────────────────────
_exchange = None

def get_exchange():
    global _exchange
    if _exchange is None:
        if not API_KEY or not API_SECRET:
            raise RuntimeError(
                "BINANCE_API_KEY/BINANCE_API_SECRET missing from .env"
            )
        _exchange = ccxt.binance({
            'apiKey': API_KEY, 'secret': API_SECRET,
            'options': {'defaultType': 'future'},
            'enableRateLimit': True,
            'timeout': 20000,
        })
        _exchange.load_markets()
    return _exchange

_RETRY_EXCEPTIONS = (
    ccxt.NetworkError,
    ccxt.RequestTimeout,
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
)

def retry_call(fn, *args, retries=RETRY_ATTEMPTS, base_delay=RETRY_BASE_DELAY, **kwargs):
    """Retry network-sensitive calls with exponential backoff."""
    last_exc = None
    for attempt in range(retries):
        try:
            return fn(*args, **kwargs)
        except _RETRY_EXCEPTIONS as e:
            last_exc = e
            if attempt == retries - 1:
                break
            time.sleep(base_delay * (2 ** attempt))
    raise last_exc

def _sanitize_error(text):
    """Redact one-time HMAC signatures from error messages before emailing."""
    return re.sub(r"signature=[0-9a-f]{16,}", "signature=<redacted>", str(text))

def send_error_alert(subject, message):
    """Best-effort error-only email alert via the project's qqmail sender."""
    try:
        if not os.path.exists(QQMAIL_SENDER):
            return
        subprocess.run(
            [sys.executable, QQMAIL_SENDER, _sanitize_error(subject), _sanitize_error(message)],
            timeout=20, capture_output=True, check=False
        )
    except Exception:
        pass

# ── State ──────────────────────────────────────────────────
def _state_lock():
    """Acquire an exclusive advisory lock for state.json (no-op if fcntl missing)."""
    if fcntl is None:
        return None
    lock_fd = os.open(STATE_LOCK_FILE, os.O_CREAT | os.O_WRONLY)
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    return lock_fd

def _state_unlock(lock_fd):
    if lock_fd is not None and fcntl is not None:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)

def _read_state_unlocked():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return None


def _write_state_unlocked(s):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f, indent=2, default=str)
    os.replace(tmp, STATE_FILE)


def load_state():
    lock_fd = _state_lock()
    try:
        current = _read_state_unlocked()
        if current is not None:
            return current
        return {"phase": 1, "model": "defensive", "daily_start_balance": 0,
                "daily_loss": 0, "daily_trades": 0, "last_reset": "",
                "stopped": False, "consecutive_losses": 0, "trade_log": [],
                "trailing": {}, "partial_tp": {}, "monitor_positions": {},
                "score_exit_pending": {}}
    finally:
        _state_unlock(lock_fd)

def save_state(s):
    lock_fd = _state_lock()
    try:
        current = _read_state_unlocked()
        if isinstance(current, dict) and "monitor_positions" in current:
            s["monitor_positions"] = current["monitor_positions"]
        _write_state_unlocked(s)
    finally:
        _state_unlock(lock_fd)

def monitor_load_state():
    """Shared state for position_monitor; monitor data lives in state.json."""
    state = load_state()
    state.setdefault("monitor_positions", {})
    legacy = os.path.join(WORKDIR, "monitor_state.json")
    if not state["monitor_positions"] and os.path.exists(legacy):
        try:
            with open(legacy) as f:
                legacy_data = json.load(f)
            if isinstance(legacy_data, dict):
                state["monitor_positions"] = legacy_data
        except Exception:
            pass
    return state

def monitor_save_state(state):
    lock_fd = _state_lock()
    try:
        current = _read_state_unlocked()
        if not isinstance(current, dict):
            current = {}
        current["monitor_positions"] = state.get("monitor_positions", {})
        _write_state_unlocked(current)
    finally:
        _state_unlock(lock_fd)

def get_total_equity(ex):
    """Total wallet equity incl. unrealized PnL; falls back to USDT total, then free."""
    try:
        bal = ex.fetch_balance()
        info = bal.get("info") or {}
        margin = info.get("totalMarginBalance")
        if margin:
            return float(margin)
        total = (bal.get("total") or {}).get("USDT")
        if total:
            return float(total)
    except Exception:
        pass
    try:
        return get_balance()
    except Exception:
        return 0.0

def fetch_realized_pnl_from_trades(ex, symbol):
    """Best-effort realized PnL from the most recent closing fill."""
    try:
        sym = symbol.replace("/USDT:USDT", "").replace("USDT", "/USDT:USDT")
        trades = ex.fetch_my_trades(sym, limit=20)
        close_trades = [
            t for t in trades
            if float((t.get("info") or {}).get("realizedPnl", 0) or 0) != 0
        ]
        if not close_trades:
            return None, False
        close_trades.sort(key=lambda t: t.get("timestamp") or 0)
        t = close_trades[-1]
        pnl = float((t.get("info") or {}).get("realizedPnl", 0) or 0)
        pnl -= float((t.get("fee") or {}).get("cost", 0) or 0)
        return pnl, True
    except Exception:
        return None, False

def record_close(symbol, side, realized_pnl, reason, state=None, ex=None):
    """Record a closed position so daily_loss and metrics see monitor/algo closes."""
    if state is None:
        state = load_state()
    if ex is not None:
        real, ok = fetch_realized_pnl_from_trades(ex, symbol)
        if ok:
            realized_pnl = real
    if realized_pnl < 0:
        state["consecutive_losses"] = state.get("consecutive_losses", 0) + 1
        state["daily_loss"] = state.get("daily_loss", 0) + abs(realized_pnl)
    else:
        state["consecutive_losses"] = 0
    state["trade_log"].append({
        "action": "close", "symbol": symbol, "side": side,
        "reason": reason, "pnl": realized_pnl,
        "time": datetime.now(timezone.utc).isoformat()
    })
    save_state(state)
    return state

def recalculate_daily_loss(state):
    """Recompute today's realized loss from Binance income history."""
    try:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        ex = get_exchange()
        if not hasattr(ex, "fetch_income_history"):
            return
        incomes = retry_call(ex.fetch_income_history, "USDT", limit=200)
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

def reset_daily(s, balance, ex=None):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    equity = get_total_equity(ex) if ex is not None else balance
    if s.get("last_reset") != today:
        s["daily_start_balance"] = equity
        s["daily_loss"] = 0; s["daily_trades"] = 0
        s["last_reset"] = today; s["stopped"] = False
        s["score_exit_pending"] = {}
    if "daily_start_balance" not in s or s["daily_start_balance"] == 0:
        s["daily_start_balance"] = equity

# ── Live Performance Metrics ─────────────────────────────
def compute_live_metrics(state):
    """Rolling realized metrics from trade_log for model feedback."""
    closed = [
        t for t in state.get("trade_log", [])
        if t.get("action") == "close" and t.get("pnl") is not None
    ]
    wins = [t["pnl"] for t in closed if t["pnl"] > 0]
    losses = [t["pnl"] for t in closed if t["pnl"] <= 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    trades = len(closed)
    win_rate = len(wins) / trades if trades else 0.0
    avg_win = gross_win / len(wins) if wins else 0.0
    avg_loss = gross_loss / len(losses) if losses else 0.0
    payoff = avg_win / avg_loss if avg_loss > 0 else 0.0
    profit_factor = gross_win / gross_loss if gross_loss > 0 else (gross_win if trades else 0)

    risk_of_ruin = 1.0
    if win_rate > 0 and payoff > 0:
        try:
            risk_of_ruin = ((1 - win_rate) / win_rate) ** (1 / payoff)
            risk_of_ruin = min(max(risk_of_ruin, 0.0), 1.0)
        except Exception:
            risk_of_ruin = 1.0

    # Max drawdown of realized cumulative PnL.
    cum = 0.0
    peak = 0.0
    max_dd = 0.0
    for t in closed:
        cum += t["pnl"]
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)

    return {
        "trades": trades,
        "win_rate": win_rate,
        "profit_factor": profit_factor,
        "payoff_ratio": payoff,
        "max_drawdown_usd": max_dd,
        "risk_of_ruin": risk_of_ruin,
    }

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

    metrics = compute_live_metrics(s)
    if metrics["trades"] >= 5 and metrics["profit_factor"] < 0.8:
        s["model"] = "defensive"
    if metrics["risk_of_ruin"] > 0.05:
        s["model"] = "defensive"
    if (metrics["trades"] >= 10 and metrics["profit_factor"] >= 1.5
            and s.get("model") == "defensive" and metrics["win_rate"] >= 0.45):
        s["model"] = "balanced"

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
def _base_symbol(sym):
    """Normalize scanner/ccxt symbols to a common base, e.g. DOGEUSDT and DOGE/USDT:USDT -> DOGE."""
    s = str(sym or "")
    s = s.replace("/USDT:USDT", "")
    if s.endswith("USDT"):
        s = s[:-4]
    return s


def get_open_stop_loss_pct(symbol, side, entry_price):
    """Derive the actual stop-loss distance from the exchange's open STOP algo order."""
    if not entry_price:
        return None
    try:
        api_sym = get_exchange().market(symbol)["id"]
        protect_side = "sell" if side == "long" else "buy"
        orders = open_close_position_orders(
            api_sym, protect_side, ("STOP_MARKET", "STOP"))
        if orders:
            trigger = float(orders[-1].get("triggerPrice", 0) or 0)
            if trigger > 0:
                if side == "long":
                    return max((entry_price - trigger) / entry_price, 0.0)
                return max((trigger - entry_price) / entry_price, 0.0)
    except Exception:
        pass
    return None


def current_position_risk(positions, state, balance):
    """Estimated stop-loss risk of open positions as a fraction of balance."""
    risk = 0.0
    open_entries = {}
    for entry in (state or {}).get("trade_log", []):
        if entry.get("action") == "open":
            open_entries[_base_symbol(entry.get("symbol"))] = entry
    for p in positions:
        sym = _base_symbol(p.get("symbol"))
        stop = None
        if sym in open_entries and open_entries[sym].get("stop_loss_pct"):
            stop = float(open_entries[sym]["stop_loss_pct"])
        if stop is None:
            side = str(p.get("side", "")).lower()
            entry_price = float(p.get("entryPrice", 0) or 0)
            stop = get_open_stop_loss_pct(p.get("symbol"), side, entry_price)
        if stop is None:
            stop = 0.05
        notional = position_notional(p)
        risk += notional * stop / max(balance, 1)
    return risk

def calculate_position_size(balance, stop_loss_pct=0.05, conviction="WEAK",
                            positions=None, state=None, model="balanced"):
    """
    Risk-based sizing: risk the model's risk_pct of balance if the stop is hit.
    Nominal = balance × risk_pct / max(stop_loss_pct, 5%), capped at balance.
    Scales down when open positions already consume the portfolio risk target.
    """
    effective_stop = max(float(stop_loss_pct or 0), 0.05)
    model_cfg = RISK_MODELS.get(model, RISK_MODELS["balanced"])
    risk_pct = model_cfg["risk_pct"]
    metrics = compute_live_metrics(state or {})
    if metrics["trades"] >= 5 and (metrics["profit_factor"] < 1.0
                                   or metrics["risk_of_ruin"] > 0.03):
        risk_pct *= 0.5

    nominal = balance * risk_pct / effective_stop

    if positions is not None:
        current_risk = current_position_risk(positions, state, balance)
        remaining = max(TARGET_PORTFOLIO_RISK - current_risk, risk_pct * 0.5)
        portfolio_capped = balance * remaining / effective_stop
        nominal = min(nominal, portfolio_capped)

    return round(min(nominal, balance), 2)

# ── Risk Checks ────────────────────────────────────────────
def check_circuit_breaker(s, balance, ex=None):
    """If daily equity loss exceeds cap, lock account for 24h."""
    model_cfg = RISK_MODELS.get(s.get("model"), RISK_MODELS["balanced"])
    start = s.get("daily_start_balance") or balance
    equity = get_total_equity(ex) if ex is not None else balance
    daily_pnl = equity - start

    if daily_pnl <= -(start * model_cfg["daily_loss_cap"]):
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


def position_notional(p):
    """Best-effort notional exposure from a ccxt position object."""
    raw = p.get("notional")
    if raw is None:
        contracts = abs(float(p.get("contracts", 0) or 0))
        mark = float(p.get("markPrice", 0) or p.get("mark_price", 0) or 0)
        return contracts * mark
    return abs(float(raw))


def check_exposure(positions, balance, direction, nominal_usd):
    """Reject entries that would push total or same-direction notional too high."""
    total = sum(position_notional(p) for p in positions)
    target_side = "long" if direction == "buy" else "short"
    same = sum(
        position_notional(p) for p in positions
        if str(p.get("side", "")).lower() == target_side
    )
    total_max = balance * MAX_TOTAL_NOTIONAL_MULT
    same_max = balance * MAX_SAME_DIRECTION_MULT
    if total + nominal_usd > total_max:
        return False, (
            f"total notional ${total + nominal_usd:.0f} > "
            f"${total_max:.0f} (${total:.0f} held)"
        )
    if same + nominal_usd > same_max:
        return False, (
            f"{direction} notional ${same + nominal_usd:.0f} > "
            f"${same_max:.0f} (${same:.0f} held)"
        )
    return True, "ok"

# ── Liquidity and Concentration Checks ────────────────────
_ohlcv_cache = {}

def get_recent_returns(symbol, limit=CORRELATION_WINDOW):
    global _ohlcv_cache
    key = (symbol, limit)
    if key in _ohlcv_cache:
        return _ohlcv_cache[key]
    try:
        sym = symbol.replace("USDT", "/USDT:USDT")
        ohlcv = get_exchange().fetch_ohlcv(sym, "1h", limit=limit + 1)
        closes = [float(c[4]) for c in ohlcv]
        returns = [
            closes[i] / closes[i - 1] - 1
            for i in range(1, len(closes))
            if closes[i - 1] > 0
        ]
        _ohlcv_cache[key] = returns[-limit:]
    except Exception:
        _ohlcv_cache[key] = []
    return _ohlcv_cache[key]

def _pearson(xs, ys):
    if len(xs) != len(ys) or len(xs) < 5:
        return None
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = sum((x - mx) ** 2 for x in xs) ** 0.5
    dy = sum((y - my) ** 2 for y in ys) ** 0.5
    if dx == 0 or dy == 0:
        return None
    return num / (dx * dy)

def check_correlation(positions, candidate_symbol):
    """Reject a candidate that is too correlated with an existing position."""
    cand_ret = get_recent_returns(candidate_symbol)
    if len(cand_ret) < 5:
        return True, "ok"
    for p in positions:
        held = str(p.get("symbol", "")).replace("/USDT:USDT", "")
        if held == candidate_symbol:
            continue
        held_ret = get_recent_returns(held)
        corr = _pearson(cand_ret, held_ret)
        if corr is not None and corr > MAX_CORRELATION:
            return False, f"corr {held} {corr:.2f} > {MAX_CORRELATION:.2f}"
    return True, "ok"

_orderbook_cache = {}

def check_depth(symbol, nominal_usd):
    """Reject if 0.5% order-book depth cannot cover a meaningful slice of the order."""
    try:
        sym = symbol.replace("USDT", "/USDT:USDT")
        now = time.time()
        cached = _orderbook_cache.get(sym)
        if cached and now - cached[0] < ORDER_BOOK_CACHE_TTL:
            book = cached[1]
        else:
            book = retry_call(get_exchange().fetch_order_book, sym, ORDER_BOOK_LIMIT)
            _orderbook_cache[sym] = (now, book)
        if not book.get("bids") or not book.get("asks"):
            return True, "ok"
        mid = (float(book["bids"][0][0]) + float(book["asks"][0][0])) / 2
        depth = 0.0
        for price, qty in book["bids"]:
            if float(price) >= mid * 0.995:
                depth += float(price) * float(qty)
        for price, qty in book["asks"]:
            if float(price) <= mid * 1.005:
                depth += float(price) * float(qty)
        if depth < nominal_usd * MIN_DEPTH_MULT:
            return False, f"depth ${depth:.0f} < {MIN_DEPTH_MULT:.0%} of nominal ${nominal_usd:.0f}"
    except Exception:
        pass
    return True, "ok"

# ── Executor ───────────────────────────────────────────────
def get_active_positions():
    raw = retry_call(get_exchange().fetch_positions)
    return [p for p in raw if float(p.get("contracts", 0)) > 0]

def get_balance():
    b = retry_call(get_exchange().fetch_balance)
    return b.get("USDT", {}).get("free", 0) or 0

def get_account_equity():
    """Wallet balance plus unrealized PnL, used for risk sizing and circuit breaker."""
    b = retry_call(get_exchange().fetch_balance)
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
        r = retry_call(requests.get, url, headers=headers, timeout=10)
    elif method == "DELETE":
        r = retry_call(requests.delete, url, headers=headers, timeout=10)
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

def _signed_algo_body(params):
    query = urlencode(sorted(params.items()))
    signature = hmac.new(API_SECRET.encode(), query.encode(),
                         hashlib.sha256).hexdigest()
    return query + "&signature=" + signature


def _post_algo_order(params_builder, attempts=2, retry_delay=2):
    """Post a signed Binance algo order, rebuilding timestamp/params on retry."""
    last_exc = None
    for attempt in range(attempts):
        params = params_builder()
        body = _signed_algo_body(params)
        r = None
        try:
            r = requests.post(
                "https://fapi.binance.com/fapi/v1/algoOrder",
                data=body,
                headers={"X-MBX-APIKEY": API_KEY,
                         "Content-Type": "application/x-www-form-urlencoded"},
                timeout=10,
            )
            r.raise_for_status()
            return r.json()
        except requests.HTTPError as e:
            text = r.text if r is not None else ""
            last_exc = RuntimeError(f"Binance {r.status_code} {text}")
            if "-1021" not in text:
                raise last_exc from None
        except _RETRY_EXCEPTIONS as e:
            last_exc = e
        if attempt < attempts - 1:
            time.sleep(retry_delay)
    raise last_exc


def place_algo_order(symbol, side, order_type, trigger_price, position_side="BOTH"):
    """Place a conditional STOP_MARKET/TAKE_PROFIT_MARKET via Binance Algo Order API."""
    def build_params():
        ts = int(time.time() * 1000)
        return {
            "algoType": "CONDITIONAL",
            "symbol": symbol,
            "side": side.upper(),
            "positionSide": position_side.upper(),
            "type": order_type,
            "triggerPrice": str(float(trigger_price)),
            "workingType": "CONTRACT_PRICE",
            "closePosition": "true",
            "clientAlgoId": f"at_{ts}_{order_type[0]}",
            "timestamp": ts,
        }
    return _post_algo_order(build_params)


def current_position_side(ex, sym):
    try:
        for p in ex.fetch_positions([sym]):
            if abs(float(p.get("contracts", 0))) > 0:
                return (p.get("info") or {}).get("positionSide") or "BOTH"
    except:
        pass
    return "BOTH"

def calculate_safe_order_amount(ex, sym, side, nominal_usd, price):
    """Round order size up to Binance's $5 min notional without the +1-contract bug."""
    amount = nominal_usd / price
    amount = float(ex.amount_to_precision(sym, amount))
    if amount * price >= 5:
        return amount
    market = ex.market(sym)
    step_size = None
    if market.get("info") and market["info"].get("filters"):
        for f in market["info"]["filters"]:
            if f.get("filterType") == "LOT_SIZE":
                step_size = float(f.get("stepSize", 0))
                break
    if not step_size or step_size <= 0:
        prec = market.get("precision", {}).get("amount")
        if isinstance(prec, int):
            step_size = 10 ** -prec
        elif isinstance(prec, float):
            step_size = prec
        else:
            step_size = 1e-6
    min_amount = 5.01 / price
    adjusted = math.ceil(min_amount / step_size) * step_size
    adjusted = float(ex.amount_to_precision(sym, adjusted))
    if adjusted * price > max(2 * nominal_usd, 50.0):
        raise RuntimeError(
            f"min notional adjustment too large for {sym}: "
            f"{adjusted * price:.2f} USD exceeds safety threshold"
        )
    return adjusted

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
    amount = calculate_safe_order_amount(ex, sym, side, nominal_usd, price)

    # Limit first, then market fallback; reconcile fills to avoid double sizing.
    filled_qty = 0.0
    filled_cost = 0.0
    try:
        limit_px = float(ex.price_to_precision(
            sym, price * (0.999 if side == "buy" else 1.001)))
        limit_order = ex.create_order(sym, "limit", side, float(amount), limit_px)
        time.sleep(3)
        order = ex.fetch_order(limit_order["id"], sym)
        partial_qty = float(order.get("filled", 0) or 0)
        partial_cost = float(order.get("cost", 0) or 0) or (
            partial_qty * float(order.get("average") or price)
        )
        filled_qty += partial_qty
        filled_cost += partial_cost

        if order["status"] != "closed":
            ex.cancel_order(limit_order["id"], sym)
            remaining = float(amount) - filled_qty
            if remaining > 0:
                market_order = ex.create_order(sym, "market", side, remaining)
                market_qty = float(
                    market_order.get("filled")
                    or market_order.get("amount")
                    or remaining
                )
                market_cost = float(market_order.get("cost", 0) or 0) or (
                    market_qty * float(market_order.get("average") or price)
                )
                filled_qty += market_qty
                filled_cost += market_cost
    except Exception:
        try:
            existing_qty = sum(
                abs(float(p.get("contracts", 0) or 0))
                for p in ex.fetch_positions([sym])
            )
        except Exception:
            existing_qty = 0.0
        filled_qty = existing_qty
        filled_cost = existing_qty * price
        remaining = float(amount) - filled_qty
        if remaining > 0:
            market_order = ex.create_order(sym, "market", side, remaining)
            market_qty = float(
                market_order.get("filled")
                or market_order.get("amount")
                or remaining
            )
            market_cost = float(market_order.get("cost", 0) or 0) or (
                market_qty * float(market_order.get("average") or price)
            )
            filled_qty += market_qty
            filled_cost += market_cost

    if filled_qty <= 0:
        raise ValueError(f"Entry produced zero filled quantity for {symbol}")

    exec_price = filled_cost / filled_qty if filled_qty > 0 else price
    cost = filled_cost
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
        send_error_alert(
            f"[autotrade] 止损单失败 {symbol}",
            f"{symbol} STOP_MARKET algo 单两次尝试均失败，仓位已平仓保护。"
        )
        raise RuntimeError(f"STOP_LOSS FAILED for {symbol}, position closed for safety")

    tp_algo = None
    for attempt in (1, 2):
        try:
            tp_algo = place_algo_order(
                api_sym, protect_side, "TAKE_PROFIT_MARKET", tp_price, pos_side)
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
                        f"Reusing existing closePosition TP algoId={tp_algo.get('algoId')}\n")
                    break
            time.sleep(2)
    if tp_algo is None:
        close_position(symbol)
        raise RuntimeError(
            f"TAKE_PROFIT FAILED for {symbol}, position closed for safety")

    return {"symbol": symbol, "side": side, "price": exec_price,
            "entry_price": exec_price, "quantity": filled_qty,
            "nominal_usd": cost, "stop_loss": sl_price, "take_profit": tp_price,
            "sl_algo_id": sl_algo.get("algoId") if sl_algo else None,
            "tp_algo_id": tp_algo.get("algoId") if tp_algo else None,
            "time": datetime.now().isoformat()}

def cancel_stale_algo_orders(symbol):
    """Cancel leftover SL/TP/trailing conditional orders after a manual close."""
    try:
        ex = get_exchange()
        api_sym = ex.market(symbol)["id"]
        orders = list_open_algo_orders(api_sym)
        for order in orders or []:
            if str(order.get("symbol", "")).upper() != api_sym.upper():
                continue
            otype = str(order.get("orderType", "")).upper()
            if otype not in ("STOP_MARKET", "STOP", "TAKE_PROFIT_MARKET", "TRAILING_STOP_MARKET"):
                continue
            try:
                cancel_algo_order(order.get("algoId"))
            except Exception as e:
                sys.stderr.write(f"cancel stale {otype} {api_sym} failed: {e}\n")
    except Exception as e:
        sys.stderr.write(f"stale algo cleanup failed for {symbol}: {e}\n")

def close_position(symbol):
    ex = get_exchange()
    ps = ex.fetch_positions([symbol])
    for p in ps:
        contracts = abs(float(p.get("contracts", 0)))
        if contracts <= 0:
            continue
        side = "sell" if p["side"] == "long" else "buy"
        limit_order_id = None
        try:
            t = ex.fetch_ticker(symbol)
            lp = ex.price_to_precision(symbol, float(t["bid"]) if side == "sell" else float(t["ask"]))
            limit_order = ex.create_order(symbol, "limit", side, contracts, float(lp),
                                          {"reduceOnly": True})
            limit_order_id = limit_order.get("id")
            time.sleep(3)
            ps2 = ex.fetch_positions([symbol])
            if any(abs(float(p2.get("contracts", 0))) > 0 for p2 in ps2):
                if limit_order_id is not None:
                    try:
                        ex.cancel_order(limit_order_id, symbol)
                    except Exception:
                        pass
                ex.create_order(symbol, "market", side, contracts,
                                None, {"reduceOnly": True})
        except Exception:
            if limit_order_id is not None:
                try:
                    ex.cancel_order(limit_order_id, symbol)
                except Exception:
                    pass
            ex.create_order(symbol, "market", side, contracts,
                            None, {"reduceOnly": True})
    cancel_stale_algo_orders(symbol)
    return True

def cancel_legacy_trailing_orders():
    """Cancel TRAILING_STOP_MARKET leftovers from the old exit strategy."""
    try:
        orders = list_open_algo_orders()
        for order in orders or []:
            if str(order.get("orderType", "")).upper() != "TRAILING_STOP_MARKET":
                continue
            algo_id = order.get("algoId")
            cancel_algo_order(algo_id)
            sys.stderr.write(f"Cancelled legacy TRAILING_STOP_MARKET algoId={algo_id}\n")
    except Exception as e:
        sys.stderr.write(f"legacy trailing cleanup failed: {e}\n")


def ensure_fixed_take_profit_orders(positions, state):
    """Add fixed TP orders to remaining positions that only have legacy trailing."""
    ex = get_exchange()
    open_log = {
        _base_symbol(e.get("symbol")): e
        for e in state.get("trade_log", [])
        if e.get("action") == "open"
    }
    for p in positions:
        try:
            sym = p.get("symbol")
            side = str(p.get("side", "")).lower()
            api_sym = ex.market(sym)["id"]
            protect_side = "sell" if side == "long" else "buy"
            existing = open_close_position_orders(
                api_sym, protect_side, ("TAKE_PROFIT_MARKET", "TAKE_PROFIT"))
            if existing:
                continue
            entry = float(p.get("entryPrice", 0) or 0)
            if entry <= 0:
                continue
            tp_pct = (open_log.get(_base_symbol(sym)) or {}).get("take_profit_pct", 0.15)
            tp_price = entry * (1 + tp_pct) if side == "long" else entry * (1 - tp_pct)
            tp_price = float(ex.price_to_precision(sym, tp_price))
            pos_side = current_position_side(ex, sym)
            place_algo_order(api_sym, protect_side, "TAKE_PROFIT_MARKET", tp_price, pos_side)
            sys.stderr.write(f"Added fixed TP for {sym}\n")
        except Exception as e:
            sys.stderr.write(f"fixed TP setup failed for {p.get('symbol')}: {e}\n")


# ── Strategy ───────────────────────────────────────────────
def get_scanner_data():
    """Get all scanner rows. Live API first, cached file fallback."""
    try:
        r = retry_call(requests.get, SCANNER_URL, timeout=10)
        data = r.json()
        if isinstance(data, dict) and "data" in data:
            return data["data"]
        elif isinstance(data, list):
            return data
    except:
        pass
    try:
        if os.path.exists(SCANNER_CACHE):
            with open(SCANNER_CACHE) as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
    except:
        pass
    return []


def get_scanner_top(n=15):
    """Get top N coins from scanner."""
    return get_scanner_data()[:n]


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
            "raw_stop_loss_pct": round(raw_sl, 4),
            "stop_loss_pct": round(min(max(raw_sl, 0.05), MAX_STOP_LOSS_PCT), 4),
            "take_profit_pct": round(min(max(raw_tp, 0.08), MAX_TAKE_PROFIT_PCT), 4),
        }
        _tech_cache[symbol] = result
        return result
    except Exception:
        return None

def announcement_block_reason(coin):
    """Return a blocking reason if a Binance announcement forbids new entries.

    Returns None when the coin is allowed to trade. The scanner populates
    ``trade_allowed`` / ``announcement_critical`` / ``announcement_impact`` /
    ``announcement_reason`` from Binance official announcements.
    """
    symbol = str(coin.get("symbol", "") or "")
    if coin.get("trade_allowed") is False:
        return coin.get("announcement_reason") or (
            f"Binance announcement: {symbol} trading restricted")
    if coin.get("announcement_critical") or \
            str(coin.get("announcement_impact", "") or "").lower() == "bearish":
        return coin.get("announcement_reason") or (
            f"Binance announcement: {symbol} critical bearish event")
    return None


def analyze_opportunity(coin, positions, balance, model, state=None):
    """Signal analysis → direction + conviction-graded position size (long/short)."""
    # ── Binance announcement gate (delisting / settlement / critical bearish) ──
    block = announcement_block_reason(coin)
    if block:
        return None, [block]

    score = coin["score"]
    funding = coin["funding_rate"]
    oi_mc = coin["oi_mc_pct"]
    ls_raw = coin.get("ls_ratio")
    ls_known = isinstance(ls_raw, (int, float)) and ls_raw > 0
    ls = ls_raw if ls_known else None
    chg24 = coin["price_change_pct"]
    mc = coin.get("market_cap", 0)
    volume_24h = coin.get("volume_24h", 0)
    oi_delta = coin.get("oi_delta")
    market_state = coin.get("market_state", "N")
    dbs = coin.get("dbs")

    # Blue-chip exemption: high liquidity + neutral funding + no extreme crowd
    blue_chip = (volume_24h >= 50_000_000 and ls_known and 0.25 < ls < 4
                 and -0.003 < funding < 0.003)

    # Hard filters
    if score < MIN_SCORE and not blue_chip:
        return None, [f"score<{MIN_SCORE}"]
    if mc > 0 and mc < 500000: return None, ["MC too small"]
    if volume_24h < MIN_VOLUME_24H:
        return None, [f"24h volume ${volume_24h:,.0f} < ${MIN_VOLUME_24H:,.0f}"]

    tech = get_symbol_technicals(coin["symbol"])
    if tech is None:
        return None, ["no technical data"]
    if tech["adx14"] < 20:
        return None, [f"ADX {tech['adx14']:.0f} < 20 — ranging market"]
    if tech.get("raw_stop_loss_pct", 0) > MAX_RAW_ATR_STOP:
        return None, [f"ATR too wide ({tech['raw_stop_loss_pct']:.0%})"]
    stop_pct = max(tech["stop_loss_pct"], 0.05)

    # Direction decision from market state / funding-rate crowd
    if market_state == "A":
        direction = "buy"
    elif market_state == "D":
        direction = "buy"
    elif market_state == "C" and funding >= FR_POS_EXTREME:
        direction = "sell"
    elif market_state == "C":
        return None, [f"market state C but funding {funding:.2%} < {FR_POS_EXTREME:.2%}"]
    elif market_state == "B":
        return None, ["market state B — long forbidden, short reserved for C"]
    elif blue_chip:
        if tech["current"] > tech["ema50"]:
            direction = "buy"
        else:
            return None, ["blue chip below EMA50 — no long, short not allowed"]
    elif funding < -0.001:
        direction = "buy"
    else:
        return None, [f"no two-way signal: state={market_state} fund={funding:.2%}"]

    exhaustion = market_state in ("C", "D")

    # DBS hard gate (exhaustion states already encode fade direction)
    if not exhaustion:
        if direction == "buy" and dbs is not None and dbs <= -0.3:
            return None, [f"DBS {dbs:.2f} <= -0.3 — long blocked"]
        if direction == "sell" and dbs is not None and dbs >= 0.3:
            return None, [f"DBS {dbs:.2f} >= 0.3 — short blocked"]

    # Trend gate (skip for exhaustion fade entries)
    if not exhaustion:
        if direction == "buy" and tech["current"] < tech["ema50"]:
            return None, [f"price < EMA50 — long trend missing"]
        if direction == "sell" and tech["current"] > tech["ema50"]:
            return None, [f"price > EMA50 — short trend missing"]

    # OI unwinding gate
    if direction == "buy" and oi_delta is not None and oi_delta < -5 and chg24 > 0:
        return None, [f"OI divergence: ΔOI={oi_delta:.0f}% chg+{chg24:.0f}%"]
    if direction == "sell" and oi_delta is not None and oi_delta < -5 and chg24 < 0:
        return None, [f"short unwinding: ΔOI={oi_delta:.0f}% chg{chg24:.0f}%"]

    held = [_base_symbol(p["symbol"]) for p in positions]
    if _base_symbol(coin["symbol"]) in held: return None, ["already held"]

    # Same coin already traded today — enforce "different coins" rule
    if state:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        for entry in state.get("trade_log", []):
            if (entry.get("action") == "open"
                    and _base_symbol(entry.get("symbol")) == _base_symbol(coin["symbol"])):
                entry_day = entry.get("time", "")[:10]
                if entry_day == today:
                    return None, [f"{coin['symbol']} already opened today"]

    # Do not re-enter a symbol that was just closed for a low score until it recovers.
    if state:
        for entry in reversed(state.get("trade_log", [])):
            if (entry.get("action") == "close"
                    and _base_symbol(entry.get("symbol")) == _base_symbol(coin["symbol"])):
                if "score" in str(entry.get("reason", "")).lower():
                    reentry_min = BLUE_CHIP_MIN_EXIT_SCORE if blue_chip else MIN_SCORE
                    if score < reentry_min:
                        return None, [f"recent score exit blocks re-entry until score>={reentry_min}"]
                break

    # Signal grading
    if blue_chip and score < MIN_SCORE:
        conviction = "WEAK"
        reason = f"blue chip liquidity: vol=${volume_24h/1e6:.0f}M dir={direction}"
    elif direction == "buy" and (market_state == "D" or (funding < -0.003 and ls_known and ls < 1.5)):
        conviction = "STRONG"
        reason = f"short squeeze: state={market_state} fund={funding:.2%} L/S={ls if ls is not None else 0:.2f}"
    elif direction == "sell" and market_state == "C" and funding >= FR_POS_EXTREME:
        conviction = "WEAK"
        reason = f"long exhaustion: state={market_state} fund={funding:.2%} L/S={ls if ls is not None else 0:.2f}"
    elif direction == "buy" and oi_mc > 1000 and funding < -0.001 and ls_known and ls < 1.5 and -5 < chg24 < 5:
        conviction = "MODERATE"
        reason = f"compression long: OI/MC={oi_mc:.0f}% fund={funding:.2%} L/S={ls:.1f}"
    elif score > 55 and oi_mc > 500:
        conviction = "WEAK"
        reason = f"bias {direction}: score={score} OI/MC={oi_mc:.0f}%"
    elif score > 50 and mc > 5_000_000:
        conviction = "WEAK"
        reason = f"safe {direction}: MC=${mc/1e6:.1f}M"
    else:
        return None, ["no signal"]

    nominal = calculate_position_size(balance, stop_pct, conviction, positions,
                                      state, model)
    max_lev_from_sl = int(LIQUIDATION_SAFETY / max(stop_pct, 0.001))
    leverage = min(get_leverage(conviction), max_lev_from_sl, MAX_LEVERAGE)
    leverage = max(leverage, 1)
    tp_pct = tech.get("take_profit_pct", 0.15)

    return {
        "symbol": coin["symbol"], "direction": direction, "conviction": conviction,
        "nominal_usd": nominal, "stop_loss_pct": stop_pct,
        "take_profit_pct": tp_pct, "leverage": leverage,
        "score": score, "funding": funding, "oi_mc": oi_mc, "ls_ratio": ls,
        "market_state": str(coin.get("market_state", "")).upper(),
        "reason": reason
    }, []

def score_exit_threshold(entry_score_f):
    """Adaptive score exit floor; low-score blue-chip entries get a lower absolute floor."""
    if entry_score_f is None:
        return EXIT_MIN_SCORE
    if entry_score_f < MIN_SCORE:
        return max(BLUE_CHIP_MIN_EXIT_SCORE, entry_score_f - EXIT_SCORE_DROP)
    return max(EXIT_MIN_SCORE, entry_score_f - EXIT_SCORE_DROP)


def score_exit_trigger(pos, coins, state):
    """Return (triggered, threshold, current_score) for score-based exits."""
    sym = pos["symbol"].replace("/USDT:USDT", "")
    score = None
    for c in coins:
        if _base_symbol(c.get("symbol")) == sym:
            score = c.get("score")
            break
    if score is None:
        return False, None, None
    try:
        score_f = float(score)
    except (TypeError, ValueError):
        return False, None, None

    open_entry = None
    for e in state.get("trade_log", []):
        if e.get("action") == "open" and _base_symbol(e.get("symbol")) == sym:
            open_entry = e
            break

    entry_score = None
    if open_entry is not None:
        try:
            entry_score = float(open_entry.get("entry_score"))
        except (TypeError, ValueError):
            entry_score = None
    threshold = score_exit_threshold(entry_score)
    return score_f < threshold, threshold, score_f


def check_exit(pos, coins, state, balance, ignore_score_exit=False):
    """Should we close this position?"""
    sym = pos["symbol"].replace("/USDT:USDT", "")
    pnl = float(pos.get("unrealizedPnl", 0))
    entry = float(pos.get("entryPrice", 0))
    side = str(pos.get("side", "long")).lower()

    cur = 0
    funding_now = None
    score = None
    state_code = None
    for c in coins:
        if _base_symbol(c.get("symbol")) == sym:
            cur = float(c.get("mark_price") or 0)
            funding_now = c.get("funding_rate")
            score = c.get("score")
            state_code = str(c.get("market_state", "")).upper()
            break

    open_entry = None
    for e in state.get("trade_log", []):
        if e.get("action") == "open" and _base_symbol(e.get("symbol")) == sym:
            open_entry = e
            break

    if cur > 0 and entry > 0:
        pct = (cur - entry) / entry
        if side == "short": pct = -pct

        # Last-resort software stop; normal SL/TP handled by exchange algo orders.
        if pct <= -0.30:
            return True, f"emergency close at {pct:.0%}", pnl

    if state_code:
        entry_state = str((open_entry or {}).get("entry_state") or "").upper()
        if side == "long" and state_code in ("B", "C"):
            return True, f"state {state_code} no longer long-friendly", pnl
        if side == "long" and entry_state in ("A", "D") and state_code == "N":
            return True, f"state {entry_state}->N no longer long-friendly", pnl
        if side == "short" and state_code != "C":
            return True, f"state {state_code} no longer short-friendly", pnl

    if not ignore_score_exit and score is not None:
        try:
            score_f = float(score)
        except (TypeError, ValueError):
            score_f = None
        if score_f is not None:
            entry_score = (open_entry or {}).get("entry_score")
            if entry_score is not None:
                try:
                    entry_score_f = float(entry_score)
                except (TypeError, ValueError):
                    entry_score_f = None
                if (entry_score_f is not None
                        and score_f < entry_score_f - EXIT_SCORE_DROP):
                    return True, f"score {score_f:.1f} dropped from {entry_score_f:.1f}", pnl
            if score_f < EXIT_MIN_SCORE:
                return True, f"score {score_f:.1f} < {EXIT_MIN_SCORE}", pnl

    if funding_now is not None:
        try:
            funding_f = float(funding_now)
        except (TypeError, ValueError):
            funding_f = None
        if funding_f is not None:
            if side == "long" and funding_f > EXIT_ADVERSE_FUNDING_PCT:
                return True, f"adverse funding {funding_f:.2%} for long", pnl
            if side == "short" and funding_f < -EXIT_ADVERSE_FUNDING_PCT:
                return True, f"adverse funding {funding_f:.2%} for short", pnl

    return False, "", 0

# ── Main ───────────────────────────────────────────────────
def run():
    state = load_state()
    ex = get_exchange()
    balance = get_account_equity()
    reset_daily(state, balance, ex)
    recalculate_daily_loss(state)
    save_state(state)

    model, phase = determine_model_and_phase(state, balance)
    model_cfg = RISK_MODELS[model]
    positions = get_active_positions()
    coins_all = get_scanner_data()
    coins = coins_all[:15]

    if not coins:
        print("[autotrade] No scanner data")
        return

    # ── Step 1: Check exits ──
    state.setdefault("score_exit_pending", {})
    held_bases = {_base_symbol(p["symbol"]) for p in positions}
    state["score_exit_pending"] = {
        k: v for k, v in state["score_exit_pending"].items() if k in held_bases
    }
    just_closed = set()
    for pos in positions:
        base = _base_symbol(pos["symbol"])
        triggered, threshold, current_score = score_exit_trigger(pos, coins_all, state)
        was_pending = base in state["score_exit_pending"]
        score_confirmed = False
        score_reason = ""
        if triggered:
            if was_pending:
                score_confirmed = True
                score_reason = f"score {current_score:.1f} < {threshold:.1f} confirmed"
            else:
                state["score_exit_pending"][base] = {
                    "threshold": threshold,
                    "score": current_score,
                    "first_seen": datetime.now(timezone.utc).isoformat(),
                }
        else:
            state["score_exit_pending"].pop(base, None)

        should_close, reason, realized_pnl = check_exit(
            pos, coins_all, state, balance, ignore_score_exit=True)
        if should_close:
            score_confirmed = True
            score_reason = reason
        elif score_confirmed:
            should_close = True
            reason = score_reason

        if should_close:
            sym = pos["symbol"].replace("/USDT:USDT", "")
            side = str(pos.get("side", "long")).lower()
            print(f"[autotrade] CLOSE {pos['symbol']}: {reason}")
            just_closed.add(base)
            close_position(pos["symbol"])
            record_close(pos["symbol"], side, realized_pnl, reason, state=state, ex=ex)
            state["score_exit_pending"].pop(base, None)

    save_state(state)
    state = load_state()
    positions = get_active_positions()
    cancel_legacy_trailing_orders()
    ensure_fixed_take_profit_orders(positions, state)

    # ── Step 2: Circuit breaker ──
    if check_circuit_breaker(state, balance, ex):
        print(f"[autotrade] Circuit breaker — daily loss cap hit. Stopped for today.")
        send_error_alert(
            "[autotrade] 日亏熔断触发",
            f"日亏达到熔断线，今日停止开仓。余额 ${balance:.2f}，"
            f"模型 {model}，日亏累计 ${state.get('daily_loss', 0):.2f}。"
        )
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
        if _base_symbol(coin.get("symbol")) in just_closed:
            continue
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
    ok, reason = check_exposure(positions, balance, best["direction"], best["nominal_usd"])
    if not ok:
        print(f"[autotrade] REJECT {best['symbol']}: {reason}")
        save_state(state)
        return
    ok, reason = check_correlation(positions, best["symbol"])
    if not ok:
        print(f"[autotrade] REJECT {best['symbol']}: {reason}")
        save_state(state)
        return
    ok, reason = check_depth(best["symbol"], best["nominal_usd"])
    if not ok:
        print(f"[autotrade] REJECT {best['symbol']}: {reason}")
        save_state(state)
        return

    # Execute
    print(f"[autotrade] OPEN {best['symbol']} [{model}:{best['conviction']}] "
          f"${best['nominal_usd']:.0f} nom {best.get('leverage',10)}x | SL={best['stop_loss_pct']:.1%} TP={best.get('take_profit_pct',0.15):.0%} | {best['reason']}")
    result = open_position(best["symbol"], best["direction"], best["nominal_usd"], best["stop_loss_pct"], best.get("leverage", 10), best.get("take_profit_pct", 0.15))

    state["daily_trades"] += 1
    state["trade_log"].append({
        "action": "open", "symbol": best["symbol"], "conviction": best["conviction"],
        "nominal_usd": best["nominal_usd"], "model": model, "phase": phase,
        "direction": best["direction"], "stop_loss_pct": best["stop_loss_pct"],
        "take_profit_pct": best["take_profit_pct"], "leverage": best.get("leverage", 10),
        "entry_score": best.get("score"), "entry_state": best.get("market_state"),
        "time": datetime.now(timezone.utc).isoformat()
    })

    # ── Step 5: Summary ──
    positions = get_active_positions()
    pnl = sum(float(p.get("unrealizedPnl", 0)) for p in positions)
    held_symbols = {p["symbol"].replace("/USDT:USDT", "") for p in positions}
    state.setdefault("trailing", {})
    for sym in list(state["trailing"]):
        if sym not in held_symbols:
            state["trailing"].pop(sym, None)
    state.setdefault("partial_tp", {})
    for sym in list(state["partial_tp"]):
        if sym not in held_symbols:
            state["partial_tp"].pop(sym, None)
    print(f"[autotrade] Done | Phase:{phase} Model:{model} | "
          f"Bal=${balance:.2f} | Pos={len(positions)} | PnL=${pnl:.2f} | "
          f"Trades today:{state['daily_trades']} | Losses streak:{state.get('consecutive_losses',0)}")

    save_state(state)

def _main():
    try:
        run()
    except Exception as e:
        send_error_alert(
            f"[autotrade] 运行异常 {datetime.now(timezone.utc).strftime('%m-%d %H:%M')}Z",
            f"autotrade.py 异常退出：{e}",
        )
        raise

if __name__ == "__main__":
    _main()
