"""Command-line interface for the daytrade engine."""
from __future__ import annotations

import argparse
import time
from datetime import datetime, timezone

from .backtest import load_regime_series, simulate, summarize
from .config import (
    TradingConfig,
    SessionConfig,
    WatchlistConfig,
    CostConfig,
)
from .cost_model import CostModel
from .klines import init_db, ensure, load
from .paper import Journal, PaperEngine


def cmd_collect(args):
    conn = init_db()
    now = int(time.time() * 1000)
    start = now - args.hours * 3600 * 1000
    symbols = args.symbols.split(",") if args.symbols else list(WatchlistConfig().symbols)
    counts = ensure(conn, symbols, args.interval, start_ms=start, end_ms=now)
    for symbol, count in counts.items():
        print(f"{symbol}: {count} bars")
    conn.close()


def cmd_backtest(args):
    cfg = TradingConfig()
    scfg = SessionConfig()
    cost = CostModel(CostConfig())
    symbols = args.symbols.split(",") if args.symbols else list(WatchlistConfig().symbols)

    conn = init_db()
    all_trades = []
    total_bars = 0
    window_start_ms = None
    window_end_ms = None
    for symbol in symbols:
        bars = load(conn, symbol, "5m")
        if args.days is not None:
            now_ms = int(time.time() * 1000)
            cutoff = now_ms - args.days * 24 * 3600 * 1000
            bars = [b for b in bars if b.ts >= cutoff]
        if not bars:
            print(f"{symbol}: no stored klines")
            continue
        total_bars += len(bars)
        window_start_ms = (
            min(window_start_ms, bars[0].ts)
            if window_start_ms is not None
            else bars[0].ts
        )
        window_end_ms = (
            max(window_end_ms, bars[-1].ts)
            if window_end_ms is not None
            else bars[-1].ts
        )
        regime = load_regime_series(symbol)
        trades, equity = simulate(symbol, bars, regime, cfg, scfg, cost)
        stats = summarize(trades, equity)
        stats["symbol"] = symbol
        all_trades.extend(trades)
        print(
            f"{symbol}: {stats['trades']} trades, win {stats['win_rate']:.0%}, "
            f"net {stats['net_pnl']:.4f}, PF {stats['profit_factor']:.2f}, "
            f"DD {stats['max_drawdown']:.4f}"
        )
    conn.close()

    if window_start_ms is not None:
        start_s = datetime.fromtimestamp(
            window_start_ms / 1000, timezone.utc
        ).isoformat()
        end_s = datetime.fromtimestamp(
            window_end_ms / 1000, timezone.utc
        ).isoformat()
        print(
            f"window: {start_s} -> {end_s} | bars={total_bars} "
            f"| symbols={len(symbols)}"
        )
    agg_equity = [0.0]
    for t in sorted(all_trades, key=lambda t: t["exit_ts"]):
        agg_equity.append(agg_equity[-1] + t["pnl"])
    agg = summarize(all_trades, agg_equity)
    print(
        f"AGGREGATE: {agg['trades']} trades, win {agg['win_rate']:.0%}, "
        f"net {agg['net_pnl']:.4f}, PF {agg['profit_factor']:.2f}, "
        f"DD {agg['max_drawdown']:.4f}"
    )


def cmd_paper(args):
    from .klines import init_db as _init_db, load as _load

    conn = _init_db()
    now = int(time.time() * 1000)
    start = now - 4 * 3600 * 1000
    bars_by_symbol = {}
    for symbol in WatchlistConfig().symbols:
        bars = _load(conn, symbol, "5m", start_ms=start, end_ms=now)
        if bars:
            bars_by_symbol[symbol] = bars
    conn.close()

    engine = PaperEngine(notional=args.notional)
    events = engine.run_once(bars_by_symbol=bars_by_symbol)
    for event in events:
        print(event)
    if not events:
        print("no paper events")


def cmd_journal(args):
    journal = Journal()
    for row in journal.recent(args.limit):
        print(
            f"#{row['id']} {row['symbol']} {row['side']} {row['kind']} "
            f"pnl={row['pnl']:.4f} reason={row['reason']}"
        )


def main(argv=None):
    parser = argparse.ArgumentParser(prog="daytrade", description="Funding-scanner daytrade engine")
    sub = parser.add_subparsers(dest="command", required=True)

    p_collect = sub.add_parser("collect", help="collect and store klines")
    p_collect.add_argument("--symbols")
    p_collect.add_argument("--interval", default="5m")
    p_collect.add_argument("--hours", type=int, default=24)
    p_collect.set_defaults(func=cmd_collect)

    p_backtest = sub.add_parser("backtest", help="replay stored klines against snapshots")
    p_backtest.add_argument("--symbols")
    p_backtest.add_argument(
        "--days",
        type=int,
        default=None,
        help="restrict to the last N days of stored klines (omit for full window)",
    )
    p_backtest.set_defaults(func=cmd_backtest)

    p_paper = sub.add_parser("paper", help="run one paper-trading pass")
    p_paper.add_argument("--notional", type=float, default=1000.0)
    p_paper.set_defaults(func=cmd_paper)

    p_journal = sub.add_parser("journal", help="show recent paper trades")
    p_journal.add_argument("--limit", type=int, default=20)
    p_journal.set_defaults(func=cmd_journal)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
