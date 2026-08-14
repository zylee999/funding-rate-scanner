"""Stateful paper-trading loop and persistent journal."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .bars import Bar
from .config import (
    TradingConfig,
    SessionConfig,
    WatchlistConfig,
    DAYTRADE_DB,
    SCANNER_URL,
    SCAN_FALLBACK,
)
from .cost_model import CostModel
from .exits import exit_for_bar
from .indicators import compute
from .regime import load_rows, qualify, policy_for
from .session import previous_settlement, session_for, to_dt, to_ms
from .strategies import evaluate

SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER,
    symbol TEXT,
    side TEXT,
    kind TEXT,
    state TEXT,
    entry REAL,
    exit REAL,
    qty REAL,
    notional REAL,
    pnl REAL,
    reason TEXT,
    created_at TEXT
);
"""


class Journal:
    def __init__(self, path: str | Path = DAYTRADE_DB):
        self.path = Path(path)
        conn = sqlite3.connect(str(self.path))
        conn.executescript(SCHEMA)
        conn.commit()
        conn.close()

    def record(self, trade: dict):
        conn = sqlite3.connect(str(self.path))
        conn.execute(
            """
            INSERT INTO paper_trades
            (ts, symbol, side, kind, state, entry, exit, qty, notional, pnl, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trade.get("ts"),
                trade.get("symbol"),
                trade.get("side"),
                trade.get("kind"),
                trade.get("state"),
                trade.get("entry"),
                trade.get("exit"),
                trade.get("qty"),
                trade.get("notional"),
                trade.get("pnl"),
                trade.get("reason"),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()
        conn.close()

    def recent(self, limit: int = 20) -> list[dict]:
        conn = sqlite3.connect(str(self.path))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM paper_trades ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]


class PaperEngine:
    def __init__(
        self,
        cfg: TradingConfig | None = None,
        scfg: SessionConfig | None = None,
        watch: WatchlistConfig | None = None,
        cost: CostModel | None = None,
        notional: float = 1000.0,
        state_path: str | Path = "paper_state.json",
    ):
        self.cfg = cfg or TradingConfig()
        self.scfg = scfg or SessionConfig()
        self.watch = watch or WatchlistConfig()
        self.cost = cost or CostModel()
        self.notional = notional
        self.state_path = Path(state_path)
        self.journal = Journal()

    def _load_state(self) -> dict:
        if self.state_path.exists():
            try:
                return json.loads(self.state_path.read_text())
            except Exception:
                pass
        return {"positions": [], "next_id": 1}

    def _save_state(self, state: dict):
        self.state_path.write_text(json.dumps(state, indent=2))

    def run_once(
        self,
        rows: list[dict] | None = None,
        bars_by_symbol: dict[str, list[Bar]] | None = None,
    ) -> list[dict]:
        rows = rows if rows is not None else load_rows(SCANNER_URL, str(SCAN_FALLBACK))
        bars_by_symbol = bars_by_symbol or {}
        row_map = {r.get("symbol"): r for r in rows}
        state = self._load_state()
        events: list[dict] = []

        # Exits first.
        kept = []
        for pos in state["positions"]:
            bars = bars_by_symbol.get(pos["symbol"], [])
            if not bars:
                kept.append(pos)
                continue
            bar = bars[-1]
            exit_price, reason = exit_for_bar(bar, pos, pos["deadline_ms"])
            if exit_price is None:
                kept.append(pos)
                continue
            pnl = self.cost.realized_pnl(
                pos["side"], pos["qty"], pos["entry"], exit_price,
                pos["atr_pct"], pos.get("funding_rate", 0.0),
            )
            trade = {
                "ts": bar.ts,
                "symbol": pos["symbol"],
                "side": pos["side"],
                "kind": pos["kind"],
                "state": pos["state"],
                "entry": pos["entry"],
                "exit": exit_price,
                "qty": pos["qty"],
                "notional": pos["notional"],
                "pnl": pnl,
                "reason": reason,
            }
            self.journal.record(trade)
            events.append({"action": "close", **trade})
        state["positions"] = kept

        # Entries.
        held = {p["symbol"] for p in state["positions"]}
        for symbol in self.watch.symbols:
            if len(state["positions"]) >= self.cfg.max_positions:
                break
            if symbol in held:
                continue
            row = row_map.get(symbol)
            ok, _ = qualify(row, self.cfg)
            if not ok:
                continue
            bars = bars_by_symbol.get(symbol, [])
            if len(bars) < 2:
                continue
            last = bars[-1]
            sess = session_for(to_dt(last.ts), self.scfg)
            orb_end = to_ms(sess.orb_end)
            or_bars = [b for b in bars if to_ms(sess.start) <= b.ts < orb_end]
            current_bars = [b for b in bars if b.ts >= to_ms(sess.start)]
            prior_start = to_ms(previous_settlement(to_dt(to_ms(sess.start) - 1)))
            prior_bars = [b for b in bars if prior_start <= b.ts < to_ms(sess.start)]
            if not or_bars:
                continue
            state_name = row.get("market_state", "N")
            policy = policy_for(state_name)
            ind = compute(current_bars, self.cfg)
            sig = evaluate(
                symbol, state_name, or_bars, current_bars, prior_bars,
                policy, self.cfg, ind, last.ts,
            )
            if sig is None:
                continue

            entry_fill = self.cost.entry_price(sig.side, sig.entry, ind["atr_pct"])
            qty = self.notional / entry_fill if entry_fill > 0 else 0.0
            pos = {
                "id": state["next_id"],
                "symbol": symbol,
                "side": sig.side,
                "kind": sig.kind,
                "state": state_name,
                "entry": sig.entry,
                "entry_fill": entry_fill,
                "stop": sig.stop,
                "target": sig.target,
                "qty": qty,
                "notional": self.notional,
                "atr_pct": ind["atr_pct"],
                "funding_rate": 0.0,
                "entry_ts": last.ts,
                "deadline_ms": to_ms(sess.deadline),
            }
            state["next_id"] += 1
            state["positions"].append(pos)
            held.add(symbol)
            events.append({"action": "open", **pos})

        self._save_state(state)
        return events
