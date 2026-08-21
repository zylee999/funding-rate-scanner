"""Replay klines against historical scanner state and produce cost-adjusted stats."""
from __future__ import annotations

import bisect
import sqlite3
from datetime import datetime, timezone

from .bars import Bar
from .config import TradingConfig, SessionConfig, HISTORY_DB
from .cost_model import CostModel
from .exits import exit_for_bar
from .indicators import compute
from .regime import policy_for
from .session import session_for, to_dt, to_ms
from .strategies import evaluate


class RegimeSeries:
    """Sorted (ts_ms, state) lookup with nearest-at-or-before semantics."""

    def __init__(self, rows: list[tuple[int, str]]):
        self.ts = [r[0] for r in rows]
        self.state = [r[1] for r in rows]

    def state_at(self, ts_ms: int) -> str:
        if not self.ts or ts_ms < self.ts[0]:
            return "N"
        idx = bisect.bisect_right(self.ts, ts_ms) - 1
        return self.state[idx]


def _parse_scanned_at(value: str) -> int:
    text = value.replace("Z", "+00:00") if isinstance(value, str) else str(value)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def load_regime_series(
    symbol: str, path=HISTORY_DB, limit: int = 10000
) -> RegimeSeries:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT s.scanned_at, sn.market_state
        FROM snapshots sn
        JOIN scans s ON sn.scan_id = s.id
        WHERE sn.symbol = ?
        ORDER BY s.scanned_at ASC
        LIMIT ?
        """,
        (symbol, limit),
    ).fetchall()
    conn.close()
    series = [(_parse_scanned_at(r["scanned_at"]), r["market_state"] or "N") for r in rows]
    series = [r for r in series if r[0] > 0]
    return RegimeSeries(series)


def _trade(pos: dict, symbol: str, exit_price: float, reason: str, pnl: float, exit_ts: int) -> dict:
    return {
        "symbol": symbol,
        "side": pos["side"],
        "kind": pos["kind"],
        "state": pos.get("state", "N"),
        "entry": pos["entry"],
        "exit": exit_price,
        "qty": pos["qty"],
        "pnl": pnl,
        "reason": reason,
        "entry_ts": pos["entry_ts"],
        "exit_ts": exit_ts,
    }


def simulate(
    symbol: str,
    bars: list[Bar],
    regime: RegimeSeries,
    cfg: TradingConfig,
    scfg: SessionConfig,
    cost: CostModel,
) -> tuple[list[dict], list[float]]:
    bars = sorted(bars, key=lambda b: b.ts)
    trades: list[dict] = []
    equity = [0.0]
    pos: dict | None = None
    or_bars: list[Bar] = []
    current_bars: list[Bar] = []
    prior_bars: list[Bar] = []
    session_start_ms: int | None = None

    for bar in bars:
        sess = session_for(to_dt(bar.ts), scfg)
        s_start_ms = to_ms(sess.start)
        if session_start_ms != s_start_ms:
            prior_bars = current_bars
            current_bars = []
            or_bars = []
            session_start_ms = s_start_ms

        current_bars.append(bar)

        if bar.ts < to_ms(sess.orb_end):
            or_bars.append(bar)
            continue

        if pos is not None:
            exit_price, reason = exit_for_bar(bar, pos, to_ms(sess.deadline))
            if exit_price is not None:
                pnl = cost.realized_pnl(
                    pos["side"], pos["qty"], pos["entry"], exit_price,
                    pos["atr_pct"], pos.get("funding_rate", 0.0),
                )
                trades.append(_trade(pos, symbol, exit_price, reason, pnl, bar.ts))
                equity.append(equity[-1] + pnl)
                pos = None
                continue

        if pos is None and or_bars:
            state = regime.state_at(bar.ts)
            policy = policy_for(state)
            ind = compute(current_bars, cfg)
            sig = evaluate(
                symbol, state, or_bars, current_bars, prior_bars,
                policy, cfg, ind, bar.ts,
            )
            if sig is not None:
                pos = {
                    "side": sig.side,
                    "kind": sig.kind,
                    "state": state,
                    "entry": sig.entry,
                    "stop": sig.stop,
                    "target": sig.target,
                    "qty": 1.0,
                    "atr_pct": ind["atr_pct"],
                    "funding_rate": 0.0,
                    "entry_ts": bar.ts,
                }

    if pos is not None and bars:
        last = bars[-1]
        pnl = cost.realized_pnl(
            pos["side"], pos["qty"], pos["entry"], last.close,
            pos["atr_pct"], pos.get("funding_rate", 0.0),
        )
        trades.append(_trade(pos, symbol, last.close, "end-of-data", pnl, last.ts))
        equity.append(equity[-1] + pnl)

    return trades, equity


def max_drawdown(equity: list[float]) -> float:
    peak = 0.0
    worst = 0.0
    for value in equity:
        peak = max(peak, value)
        worst = min(worst, value - peak)
    return abs(worst)


def summarize(trades: list[dict], equity: list[float]) -> dict:
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    gross = sum(t["pnl"] for t in wins)
    gross_loss = sum(abs(t["pnl"]) for t in losses)
    net = sum(t["pnl"] for t in trades)
    return {
        "trades": len(trades),
        "win_rate": len(wins) / len(trades) if trades else 0.0,
        "gross_pnl": gross,
        "gross_loss": gross_loss,
        "net_pnl": net,
        "profit_factor": gross / gross_loss if gross_loss > 0 else float("inf"),
        "avg_trade": net / len(trades) if trades else 0.0,
        "max_drawdown": max_drawdown(equity),
    }
