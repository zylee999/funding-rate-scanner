#!/usr/bin/env python3
"""Real-time position monitor — checks every 10s.

Exit management:
- Hard SL fallback: close if price falls 10% against the position.
- TP1: at +10% take 50% and move the remaining stop to breakeven.

State now lives in autotrade's shared state.json (monitor_positions) so
monitor-triggered PnL feeds daily_loss and live metrics.
"""
import time

import autotrade as a


TP1_PCT = 0.10
PARTIAL_TP_FRACTION = 0.50
HARD_SL_PCT = -0.10


def est_pnl_usd(price, entry, contracts, side):
    if side == "short":
        return (entry - price) * contracts
    return (price - entry) * contracts


def main():
    print("[monitor] Started", flush=True)
    last_alert = 0.0

    while True:
        try:
            state = a.monitor_load_state()
            monitor = state.setdefault("monitor_positions", {})
            ex = a.get_exchange()
            positions = a.retry_call(ex.fetch_positions)
            active = set()

            for p in positions:
                contracts = abs(float(p.get("contracts", 0) or 0))
                sym = p.get("symbol")
                if contracts <= 0 or not sym:
                    continue
                active.add(sym)

                side = str(p.get("side", "")).lower()
                entry = float(p.get("entryPrice", 0) or 0)
                if entry <= 0:
                    continue

                st = monitor.setdefault(sym, {"entry": entry, "partial_tp": False})
                st["entry"] = entry
                st.setdefault("partial_tp", False)

                ticker = a.retry_call(ex.fetch_ticker, sym)
                price = float(ticker.get("last", 0) or 0)
                if price <= 0:
                    continue

                pct = ((price - entry) / entry if side == "long"
                       else (entry - price) / entry)

                # Hard stop-loss fallback.
                if pct <= HARD_SL_PCT:
                    print(f"[monitor] HARD SL {sym}: {pct:.1%} — closing", flush=True)
                    pnl = est_pnl_usd(price, entry, contracts, side)
                    a.close_position(sym)
                    a.record_close(sym, side, pnl, "monitor_hard_sl",
                                   state=state, ex=ex)
                    monitor.pop(sym, None)
                    a.monitor_save_state(state)
                    continue

                # TP1: take half and move the remaining stop to breakeven.
                if pct >= TP1_PCT and not st["partial_tp"]:
                    print(f"[monitor] TP1 {sym}: +{pct:.1%} — close half, move SL to breakeven", flush=True)
                    ret_side = a.close_partial_position(sym, PARTIAL_TP_FRACTION)
                    if ret_side:
                        qty = max(contracts * PARTIAL_TP_FRACTION, 1)
                        pnl = est_pnl_usd(price, entry, qty, side)
                        a.record_partial_tp(sym, pnl, state=state, ex=ex)
                        a.move_sl_to_breakeven(sym, ret_side)
                    st["partial_tp"] = True
                    a.monitor_save_state(state)
                    continue

            # Clean up state for positions that have closed.
            for sym in list(monitor):
                if sym not in active:
                    monitor.pop(sym, None)
            a.monitor_save_state(state)

            time.sleep(10)
        except KeyboardInterrupt:
            break
        except Exception as e:
            print(f"[monitor] Error: {e}", flush=True)
            if time.time() - last_alert > 3600:
                a.send_error_alert("[autotrade] position_monitor 异常", str(e))
                last_alert = time.time()
            time.sleep(10)


if __name__ == "__main__":
    main()
