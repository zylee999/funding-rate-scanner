#!/usr/bin/env python3
"""P0 backtest: replay scanner snapshots through the current autotrade rules.

Uses funding_history.db scan snapshots plus Binance 1h klines for historical
technical indicators. It does not change any live trading rule.
"""

import bisect
import json
import math
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

TRADING_DIR = Path(__file__).parent
SCANNER_DIR = Path("/private/tmp/funding-rate-scanner")
DB_PATH = SCANNER_DIR / "funding_history.db"

sys.path.insert(0, str(TRADING_DIR))
import autotrade  # noqa: E402


START_LOOKBACK_H = 200
CANDIDATE_TOP_N = 15
FEES = autotrade.FEES_TAKER * 2
SLIPPAGE_PCT = autotrade.SLIPPAGE_PCT


def load_scans():
    con = sqlite3.connect(str(DB_PATH))
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT id, scanned_at FROM scans ORDER BY id").fetchall()
    con.close()
    scans = []
    for r in rows:
        try:
            ts = datetime.fromisoformat(r["scanned_at"]).timestamp()
        except Exception:
            continue
        scans.append({"id": r["id"], "time": ts})
    return scans


def load_snapshots(scans):
    con = sqlite3.connect(str(DB_PATH))
    con.row_factory = sqlite3.Row
    data = {}
    for s in scans:
        rows = con.execute(
            "SELECT * FROM snapshots WHERE scan_id = ?", (s["id"],)
        ).fetchall()
        coins = []
        for r in rows:
            c = dict(r)
            if "oi_mc_pct" not in c and c.get("oi_mc_ratio") is not None:
                c["oi_mc_pct"] = c["oi_mc_ratio"] * 100
            coins.append(c)
        data[s["id"]] = coins
    con.close()
    return data


def ema(values, period):
    k = 2 / (period + 1)
    out = [values[0]]
    for x in values[1:]:
        out.append(x * k + out[-1] * (1 - k))
    return out


def true_range(high, low, prev_close):
    return max(high - low, abs(high - prev_close), abs(low - prev_close))


def adx_from_candles(candles):
    closes = [c[4] for c in candles]
    highs = [c[2] for c in candles]
    lows = [c[3] for c in candles]
    trs = [
        true_range(highs[i], lows[i], closes[i - 1])
        for i in range(1, len(candles))
    ]
    plus_dm = []
    minus_dm = []
    for i in range(1, len(candles)):
        up = highs[i] - highs[i - 1]
        down = lows[i - 1] - lows[i]
        plus_dm.append(up if up > down and up > 0 else 0)
        minus_dm.append(down if down > up and down > 0 else 0)

    atr_series = ema(trs, 14)
    dxs = []
    for i in range(13, len(trs)):
        pdm = ema(plus_dm[: i + 1], 14)[-1]
        mdm = ema(minus_dm[: i + 1], 14)[-1]
        atr = atr_series[i]
        pdi = (pdm / atr * 100) if atr > 0 else 0
        mdi = (mdm / atr * 100) if atr > 0 else 0
        denom = pdi + mdi
        dxs.append(abs(pdi - mdi) / denom * 100 if denom > 0 else 0)
    return ema(dxs, 14)[-1] if dxs else 0


class KlineCache:
    def __init__(self, start_ms, end_ms):
        self.start_ms = start_ms
        self.end_ms = end_ms
        self.cache = {}

    def get(self, symbol):
        if symbol in self.cache:
            return self.cache[symbol]
        url = "https://fapi.binance.com/fapi/v1/klines"
        params = {
            "symbol": symbol,
            "interval": "1h",
            "startTime": self.start_ms,
            "endTime": self.end_ms,
            "limit": 1000,
        }
        try:
            r = requests.get(url, params=params, timeout=15)
            r.raise_for_status()
            data = [
                [int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4])]
                for x in r.json()
            ]
        except Exception:
            data = []
        self.cache[symbol] = data
        return data

    def tech_at(self, symbol, ts_ms):
        candles = self.get(symbol)
        if not candles:
            return None
        idx = bisect.bisect_right([c[0] for c in candles], ts_ms)
        use = candles[:idx]
        if len(use) < 60:
            return None
        closes = [c[4] for c in use]
        current = closes[-1]
        ema50 = ema(closes, 50)[-1]
        highs = [c[2] for c in use]
        lows = [c[3] for c in use]
        trs = [
            true_range(highs[i], lows[i], closes[i - 1])
            for i in range(1, len(use))
        ]
        atr14 = ema(trs, 14)[-1]
        raw_sl = (2 * atr14) / current if current > 0 else 0.10
        raw_tp = (4 * atr14) / current if current > 0 else 0.15
        return {
            "ema50": ema50,
            "current": current,
            "atr14": atr14,
            "adx14": adx_from_candles(use),
            "raw_stop_loss_pct": raw_sl,
            "stop_loss_pct": min(max(raw_sl, 0.05), autotrade.MAX_STOP_LOSS_PCT),
            "take_profit_pct": min(max(raw_tp, 0.08), autotrade.MAX_TAKE_PROFIT_PCT),
        }


def load_state_from_opens(daily_opens):
    trade_log = []
    for day, symbols in daily_opens.items():
        for sym in symbols:
            trade_log.append({"action": "open", "symbol": sym, "time": day})
    return {"trade_log": trade_log}


def main():
    scans = load_scans()
    if len(scans) < 2:
        print("Not enough scan history")
        return
    snapshots = load_snapshots(scans)

    start_ms = int((scans[0]["time"] - START_LOOKBACK_H * 3600) * 1000)
    end_ms = int((scans[-1]["time"] + 3600) * 1000)
    kc = KlineCache(start_ms, end_ms)

    # Collect candidate symbols from top-N of each snapshot to limit kline fetches.
    candidate_symbols = set()
    for scan in scans:
        coins = snapshots.get(scan["id"], [])
        top = sorted(coins, key=lambda c: c.get("score") or 0, reverse=True)[:CANDIDATE_TOP_N]
        candidate_symbols.update(c["symbol"] for c in top)
    for sym in candidate_symbols:
        kc.get(sym)

    def historical_tech(symbol):
        return kc.tech_at(symbol, int(current_ts_ms))

    autotrade.get_symbol_technicals = historical_tech

    positions = []
    realized = []
    daily_opens = {}
    balance = 200.0
    equity_history = []

    for scan in scans:
        current_ts = scan["time"]
        current_ts_ms = int(current_ts * 1000)
        coins = snapshots.get(scan["id"], [])
        coin_map = {c["symbol"]: c for c in coins}

        # Exits using snapshot marks as the simulation clock.
        kept = []
        for pos in positions:
            coin = coin_map.get(pos["symbol"])
            if coin is None or not coin.get("mark_price"):
                kept.append(pos)
                continue
            mark = float(coin["mark_price"])
            raw_pct = (mark - pos["entry"]) / pos["entry"]
            pct = raw_pct if pos["side"] == "buy" else -raw_pct
            reason = None
            exit_price = None
            pos["peak_pct"] = max(pos.get("peak_pct", 0), pct)
            if pct >= autotrade.TP1_PCT and not pos.get("partial_done"):
                partial_notional = pos["notional"] * autotrade.PARTIAL_TP_FRACTION
                pnl = partial_notional * (
                    (mark / pos["entry"] - 1) if pos["side"] == "buy"
                    else (1 - mark / pos["entry"])
                )
                balance += pnl - partial_notional * FEES
                realized.append({
                    "symbol": pos["symbol"], "side": pos["side"],
                    "entry": pos["entry"], "exit": mark,
                    "pnl": pnl, "reason": "TP1",
                    "time": datetime.fromtimestamp(current_ts, timezone.utc).isoformat(),
                })
                pos["notional"] -= partial_notional
                pos["partial_done"] = True
                kept.append(pos)
                continue
            if pct >= pos["tp_pct"]:
                reason = "TP"
                base_exit = pos["entry"] * (1 + pos["tp_pct"]) if pos["side"] == "buy" else pos["entry"] * (1 - pos["tp_pct"])
                exit_price = base_exit * (1 - SLIPPAGE_PCT) if pos["side"] == "buy" else base_exit * (1 + SLIPPAGE_PCT)
            elif pct <= -pos["sl_pct"]:
                reason = "SL"
                base_exit = pos["entry"] * (1 - pos["sl_pct"]) if pos["side"] == "buy" else pos["entry"] * (1 + pos["sl_pct"])
                exit_price = base_exit * (1 + SLIPPAGE_PCT) if pos["side"] == "buy" else base_exit * (1 - SLIPPAGE_PCT)
            elif pct <= -0.30:
                reason = "emergency"
                exit_price = mark * (1 - SLIPPAGE_PCT) if pos["side"] == "buy" else mark * (1 + SLIPPAGE_PCT)
            elif pos["peak_pct"] >= autotrade.TRAIL_ACTIVATE_PCT and pct <= pos["peak_pct"] * (1 - autotrade.TRAIL_DRAWDOWN_FROM_PEAK):
                reason = "TRAIL"
                exit_price = mark * (1 - SLIPPAGE_PCT) if pos["side"] == "buy" else mark * (1 + SLIPPAGE_PCT)
            if reason:
                pnl = pos["notional"] * ((exit_price / pos["entry"] - 1) if pos["side"] == "buy" else (1 - exit_price / pos["entry"]))
                balance += pnl - pos["notional"] * FEES
                realized.append({
                    "symbol": pos["symbol"], "side": pos["side"],
                    "entry": pos["entry"], "exit": exit_price,
                    "pnl": pnl, "reason": reason,
                    "time": datetime.fromtimestamp(current_ts, timezone.utc).isoformat(),
                })
            else:
                kept.append(pos)
        positions = kept

        top = sorted(coins, key=lambda c: c.get("score") or 0, reverse=True)[:CANDIDATE_TOP_N]
        day = datetime.fromtimestamp(current_ts, timezone.utc).strftime("%Y-%m-%d")
        daily_opens.setdefault(day, set())

        for coin in top:
            if len(positions) >= autotrade.MAX_SINGLE_POSITION:
                break
            sym = coin["symbol"]
            if sym in daily_opens[day]:
                continue
            if any(p["symbol"] == sym for p in positions):
                continue
            opp, _ = autotrade.analyze_opportunity(
                coin, positions, max(balance, 1), "defensive", None
            )
            if not opp:
                continue
            entry = float(coin.get("mark_price") or 0)
            if entry <= 0:
                continue
            notional = float(opp["nominal_usd"])
            if not autotrade.check_exposure(
                positions, max(balance, 1), opp["direction"], notional
            )[0]:
                continue
            entry = entry * (1 + SLIPPAGE_PCT) if opp["direction"] == "buy" else entry * (1 - SLIPPAGE_PCT)
            positions.append({
                "symbol": sym, "side": opp["direction"], "entry": entry,
                "notional": notional, "sl_pct": opp["stop_loss_pct"],
                "tp_pct": opp["take_profit_pct"], "opened_at": current_ts,
                "peak_pct": 0.0, "partial_done": False,
            })
            daily_opens[day].add(sym)

        mark_equity = balance
        for pos in positions:
            coin = coin_map.get(pos["symbol"])
            if coin and coin.get("mark_price"):
                mark = float(coin["mark_price"])
                pnl = pos["notional"] * ((mark / pos["entry"] - 1) if pos["side"] == "buy" else (1 - mark / pos["entry"]))
                mark_equity += pnl
        equity_history.append(mark_equity)

    wins = [t for t in realized if t["pnl"] > 0]
    losses = [t for t in realized if t["pnl"] <= 0]
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = abs(sum(t["pnl"] for t in losses))
    peak = equity_history[0] if equity_history else balance
    max_dd = 0
    for eq in equity_history:
        peak = max(peak, eq)
        max_dd = max(max_dd, peak - eq)

    returns = []
    for i in range(1, len(equity_history)):
        prev = equity_history[i - 1]
        if prev > 0:
            returns.append(equity_history[i] / prev - 1)
    n_returns = len(returns)
    mean_ret = sum(returns) / n_returns if n_returns else 0
    var_ret = (
        sum((r - mean_ret) ** 2 for r in returns) / n_returns
        if n_returns else 0
    )
    std_ret = math.sqrt(var_ret)
    periods_per_year = 24 * 365
    sharpe = (
        mean_ret / std_ret * math.sqrt(periods_per_year)
        if std_ret > 0 else None
    )
    start_equity = equity_history[0] if equity_history else balance
    end_equity = equity_history[-1] if equity_history else balance
    years = len(equity_history) / periods_per_year
    annual_return = (
        (end_equity / start_equity) ** (1 / years) - 1
        if start_equity > 0 and years > 0 else None
    )
    max_dd_pct = max_dd / max(start_equity, 1e-9)
    calmar = (
        annual_return / max_dd_pct
        if annual_return is not None and max_dd_pct > 0 else None
    )

    reasons = {}
    for t in realized:
        reasons[t["reason"]] = reasons.get(t["reason"], 0) + 1

    print(json.dumps({
        "scans": len(scans),
        "candidate_symbols": len(candidate_symbols),
        "final_balance": round(balance, 2),
        "total_return_pct": round(end_equity / start_equity - 1, 4) if start_equity else 0,
        "annual_return_pct": round(annual_return, 4) if annual_return is not None else None,
        "max_drawdown_usd": round(max_dd, 2),
        "max_drawdown_pct": round(max_dd_pct, 4),
        "sharpe": round(sharpe, 2) if sharpe is not None else None,
        "calmar": round(calmar, 2) if calmar is not None else None,
        "trades": len(realized),
        "open_positions": len(positions),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(realized), 3) if realized else 0,
        "gross_profit": round(gross_win, 2),
        "gross_loss": round(gross_loss, 2),
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
        "exit_reasons": reasons,
    }, indent=2))

    for t in realized:
        print(f"{t['time'][:16]} {t['side']:4} {t['symbol']:12} "
              f"{t['reason']:10} pnl={t['pnl']:+.2f}")


if __name__ == "__main__":
    main()
