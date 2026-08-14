# 04 — Backtest replay

**What to build:** replay klines against historical scanner snapshots and
produce cost-adjusted performance stats.

**Blocked by:** 01, 02, 03.

**Status:** ready-for-agent

- [ ] Historical snapshots align to bars by most-recent-at-or-before.
- [ ] Positions open/close with SL, TP, and session deadline rules.
- [ ] Output reports trades, win rate, gross/net PnL, profit factor, and drawdown.
