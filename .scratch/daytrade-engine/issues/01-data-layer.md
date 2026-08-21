# 01 — Intraday kline collection and session calendar

**What to build:** a way to collect and store 5m klines for the intraday
universe and compute session/opening-range/deadline boundaries from settlement
times.

**Blocked by:** None — can start immediately.

**Status:** ready-for-agent

- [ ] 5m klines can be fetched from Binance and upserted into SQLite.
- [ ] Stored klines can be loaded back by time range.
- [ ] A timestamp maps to the correct session, opening range window, and deadline.
