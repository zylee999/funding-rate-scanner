#!/usr/bin/env python3
"""Backfill exchange REALIZED_PNL closes that are missing from state.trade_log."""
import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import autotrade


STATE_FILE = Path(__file__).parent / "state.json"


def base_symbol(symbol):
    s = str(symbol or "").replace("/USDT:USDT", "")
    if s.endswith("USDT"):
        s = s[:-4]
    return s


def iso_ts(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def main():
    state = json.loads(STATE_FILE.read_text())
    ex = autotrade.get_exchange()
    raw = ex.fapiPrivateGetIncome({"limit": 200})

    realized = defaultdict(float)
    for row in raw:
        if row.get("incomeType") != "REALIZED_PNL":
            continue
        sym = base_symbol(row.get("symbol"))
        ts = int(row.get("time") or 0)
        if not sym or not ts:
            continue
        bucket = ts // 2000 * 2000
        realized[(sym, bucket)] += float(row.get("income") or 0)

    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    added = 0
    for (sym, ts), pnl in sorted(realized.items(), key=lambda kv: kv[0][1]):
        latest_open = None
        open_ts = 0
        for entry in state.get("trade_log", []):
            if entry.get("action") != "open" or base_symbol(entry.get("symbol")) != sym:
                continue
            try:
                entry_ts = datetime.fromisoformat(str(entry.get("time"))).timestamp() * 1000
            except Exception:
                continue
            if entry_ts <= ts and entry_ts >= open_ts:
                latest_open = entry
                open_ts = entry_ts

        if latest_open is None:
            continue

        has_close_after_open = any(
            entry.get("action") == "close"
            and base_symbol(entry.get("symbol")) == sym
            and entry.get("pnl") is not None
            for entry in state.get("trade_log", [])
            if entry.get("action") == "close"
            and base_symbol(entry.get("symbol")) == sym
            and entry.get("pnl") is not None
            and _entry_ts(entry) >= open_ts
        )
        if has_close_after_open:
            continue

        state["trade_log"].append({
            "action": "close",
            "symbol": sym + "USDT",
            "pnl": round(pnl, 4),
            "realized_pnl": round(pnl, 4),
            "reason": "exchange TP/SL (reconciled)",
            "time": iso_ts(ts),
        })
        if pnl < 0:
            state["consecutive_losses"] = state.get("consecutive_losses", 0) + 1
            state["daily_loss"] = state.get("daily_loss", 0.0) + abs(pnl)
        else:
            state["consecutive_losses"] = 0

        # Same-day basis: only today's (UTC) exchange closes enter the
        # closed_today cooldown, matching autotrade's reset_daily semantics.
        close_day = iso_ts(ts)[:10]
        if close_day == today_utc:
            autotrade.mark_closed_today(state, sym + "USDT", day=close_day)
        added += 1

    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    closed = sum(
        1 for entry in state["trade_log"]
        if entry.get("action") == "close" and entry.get("pnl") is not None
    )
    print(f"reconciled added={added} closed_samples={closed}")


def _entry_ts(entry):
    try:
        return datetime.fromisoformat(str(entry.get("time"))).timestamp() * 1000
    except Exception:
        return 0


if __name__ == "__main__":
    main()
