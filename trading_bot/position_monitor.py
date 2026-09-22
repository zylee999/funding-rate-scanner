#!/usr/bin/env python3
"""Real-time position monitor — checks every 10s.

Exit management:
- Hard SL fallback: close if price falls HARD_SL_PCT (-10%) against the position.
- Fixed TP/SL are handled by exchange algo orders; no trailing/partial TP here.

State lives in autotrade's shared state.json (monitor_positions) so
monitor-triggered PnL feeds daily_loss and live metrics.

2026-09-14 rewrite
------------------
原实现调用 a.monitor_load_state / a.monitor_save_state / a.record_close /
a.send_error_alert / a.retry_call —— 这些符号在当前 autotrade.py 中
**均不存在**（本地与源仓库 HEAD 皆无，见 `git show HEAD:trading_bot/autotrade.py`），
因此启动即 AttributeError，被 launchd KeepAlive 每 10s 重启一次，
/tmp/position_monitor.err 累积到 32 MB，-10% 硬止损兜底长期失效。

本版改用 autotrade 现有 API：
    load_state / save_state / get_exchange / get_active_positions /
    close_position / mark_closed_today / fetch_realized_pnl / _build_close_record
并自带 retry 包装与 stderr 告警。

告警说明：autotrade.py 不提供任何邮件/通知函数，故此处**仅写 stderr**，
不发送任何邮件（与运行约定一致）。

并发说明：全项目没有 state.json 的锁机制（state.json.lock 是无引用的死文件）。
为把「丢失更新」窗口压到最小，本模块**不在网络调用期间持有 state**：
先完成全部取价与判定，再在读改写块内 load_state → 修改 → save_state。
"""

import sys
import time

import autotrade as a


HARD_SL_PCT = -0.10
POLL_SEC = 10
RETRY_ATTEMPTS = 3
RETRY_BACKOFF_SEC = 1.0
ALERT_MIN_INTERVAL_SEC = 3600
ERR_PRINT_INTERVAL_SEC = 60

_last_alert = 0.0
_last_err_print = 0.0
# 上一次「因非 bot 仓而跳过」的 symbol 集合 —— 仅在变化时打印，避免 10s 轮询刷屏。
_last_manual_skip: set = set()


def _err(msg: str) -> None:
    """写 stderr，每分钟最多一条，避免断网时 10s 轮询刷爆日志。"""
    global _last_err_print
    now = time.time()
    if now - _last_err_print >= ERR_PRINT_INTERVAL_SEC:
        _last_err_print = now
        sys.stderr.write(msg if msg.endswith("\n") else msg + "\n")
        sys.stderr.flush()


def _alert(msg: str) -> None:
    """写 stderr 告警，每小时最多一条。不发送邮件。"""
    global _last_alert
    now = time.time()
    if now - _last_alert >= ALERT_MIN_INTERVAL_SEC:
        _last_alert = now
        sys.stderr.write(f"[monitor] ALERT {msg}\n")
        sys.stderr.flush()


def _retry(fn, *args, **kwargs):
    """指数退避重试包装（替代已不存在的 a.retry_call）。"""
    last = None
    for attempt in range(RETRY_ATTEMPTS):
        try:
            return fn(*args, **kwargs)
        except Exception as e:  # noqa: BLE001 - 逐次重试后原样抛出
            last = e
            if attempt < RETRY_ATTEMPTS - 1:
                time.sleep(RETRY_BACKOFF_SEC * (2 ** attempt))
    raise last


def est_pnl_usd(price, entry, contracts, side):
    if side == "short":
        return (entry - price) * contracts
    return (price - entry) * contracts


def _append_close_record(state: dict, raw_sym: str, reason: str, pnl: float) -> None:
    """把平仓写入 trade_log，并同步连亏/防御计数（与 autotrade.run() 口径一致）。"""
    if pnl < 0:
        state["consecutive_losses"] = state.get("consecutive_losses", 0) + 1
        state["daily_loss"] = state.get("daily_loss", 0.0) + abs(pnl)
        if state.get("model") == "defensive":
            state["_defensive_wins"] = 0
    else:
        state["consecutive_losses"] = 0
        if state.get("model") == "defensive":
            state["_defensive_wins"] = state.get("_defensive_wins", 0) + 1

    if hasattr(a, "_build_close_record"):
        rec = a._build_close_record(state, raw_sym, reason, pnl)
    else:  # 兜底：API 变更时不崩
        rec = {
            "action": "close",
            "symbol": raw_sym,
            "reason": reason,
            "pnl": pnl,
            "realized_pnl": pnl,
            "time": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
        }
    state.setdefault("trade_log", []).append(rec)


def _close_and_record(raw_sym: str, reason: str, est_pnl: float) -> None:
    """在交易所平仓，然后用**重新读取**的 state 记账并落盘。

    load_state → 修改 → save_state 之间不包含网络调用，丢失更新窗口最小。
    """
    close_ts = a.close_position(raw_sym)
    pnl = a.fetch_realized_pnl(raw_sym, since_ms=close_ts - 3_600_000)
    if pnl == 0.0 and est_pnl:
        # 交易所回报为空时退回本地估算，避免把真实亏损记成 0。
        pnl = round(float(est_pnl), 4)

    state = a.load_state()
    a.mark_closed_today(state, raw_sym)
    _append_close_record(state, raw_sym, reason, pnl)
    state.setdefault("monitor_positions", {}).pop(raw_sym, None)
    a.save_state(state)
    print(f"[monitor] closed {raw_sym} ({reason}) pnl={pnl:.4f}", flush=True)


def _prune(active: set) -> None:
    """清掉已不在交易所持仓中的 monitor_positions 记录（仅在有变化时落盘）。"""
    state = a.load_state()
    monitor = state.setdefault("monitor_positions", {})
    stale = [s for s in monitor if s not in active]
    if not stale:
        return
    for s in stale:
        monitor.pop(s, None)
    a.save_state(state)
    print(f"[monitor] pruned stale entries: {stale}", flush=True)


def _track_entries(entries: dict) -> None:
    """把当前活跃持仓写入 monitor_positions（仅在有变化时落盘）。"""
    state = a.load_state()
    monitor = state.setdefault("monitor_positions", {})
    changed = False
    for sym, entry in entries.items():
        # 注意：不能用 setdefault 后再比对 —— setdefault 已写入，比对必然相等，
        # changed 会永远为 False 导致不落盘。
        if sym not in monitor:
            monitor[sym] = {"entry": entry}
            changed = True
        elif monitor[sym].get("entry") != entry:
            monitor[sym]["entry"] = entry
            changed = True
    if changed:
        a.save_state(state)


def main():
    global _last_manual_skip
    print("[monitor] Started", flush=True)
    ex = None

    while True:
        try:
            if ex is None:
                ex = a.get_exchange()

            positions = _retry(a.get_active_positions)
            active = set()
            entries = {}
            triggers = []
            # 归属过滤（2026-09-22）：-10% 硬止损**只对 bot 自己开的仓生效**。
            # 此前本循环对全部持仓生效，会把用户手工仓也强平 —— 与「bot 槽位 +
            # 手工仓并存」的设计冲突（开仓槽位有 _bot_owned_symbols 排除手工仓，
            # 但本强平路径没有）。判定口径与 autotrade 完全一致，避免两处不一致。
            bot_owned = a._bot_owned_symbols(positions, a.load_state())
            manual_skip = set()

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
                entries[sym] = entry

                try:
                    ticker = _retry(ex.fetch_ticker, sym)
                except Exception as e:  # noqa: BLE001
                    _err(f"[monitor] ticker {sym}: {e}")
                    continue
                price = float(ticker.get("last", 0) or 0)
                if price <= 0:
                    continue

                pct = ((price - entry) / entry if side == "long"
                       else (entry - price) / entry)

                # Hard stop-loss fallback.
                if pct <= HARD_SL_PCT:
                    raw_sym = a.to_binance_symbol(sym)
                    if raw_sym not in bot_owned:
                        # 用户手工仓：只记录，绝不强平。
                        manual_skip.add(raw_sym)
                        continue
                    triggers.append((sym, side, entry, price, contracts, pct))

            global _last_manual_skip
            if manual_skip != _last_manual_skip:
                if manual_skip:
                    print(
                        f"[monitor] manual positions at/below {HARD_SL_PCT:.0%} "
                        f"skipped (not bot-owned): {sorted(manual_skip)}",
                        flush=True,
                    )
                _last_manual_skip = manual_skip

            # 网络调用结束，以下才进入读改写。
            if entries:
                _track_entries(entries)

            for sym, side, entry, price, contracts, pct in triggers:
                raw_sym = a.to_binance_symbol(sym)
                est = est_pnl_usd(price, entry, contracts, side)
                print(
                    f"[monitor] HARD SL {sym}: {pct:.1%} — closing "
                    f"(est pnl {est:+.4f})",
                    flush=True,
                )
                try:
                    _close_and_record(raw_sym, "monitor_hard_sl", est)
                except Exception as e:  # noqa: BLE001
                    _alert(f"hard SL close failed for {raw_sym}: {e}")

            # Clean up state for positions that have closed.
            _prune(active)

            time.sleep(POLL_SEC)

        except KeyboardInterrupt:
            break
        except Exception as e:  # noqa: BLE001
            ex = None  # 交易所对象可能已失效，下一轮重建
            _err(f"[monitor] Error: {e}")
            _alert(f"position_monitor 异常: {e}")
            time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
