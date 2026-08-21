# Funding Rate Scanner — Project Context

Domain vocabulary shared across the scanner, autotrade bot, and the new
`daytrade/` engine. Keep terms stable so code and tests speak the same language.

## Glossary

- **Funding rate** (`funding_rate`): decimal periodic funding charge per
  settlement. Positive = longs pay shorts. `funding_rate_pct` is the same number
  in percent. Scanner stores both.
- **Settlement / funding time**: the moment funding is exchanged. USDT-M
  perpetuals settle every 8 hours at 00:00 / 08:00 / 16:00 UTC.
- **Countdown** (`countdown_sec`): seconds until the next settlement for a
  symbol. Owned by the scanner's WebSocket/premium refresh.
- **Session**: a single intraday "day" for the `daytrade/` engine, bounded by
  two consecutive settlement times. See ADR-0001.
- **Opening range (OR)**: the high/low of the first N minutes of a session
  (default 30). The basis for ORB and fade signals.
- **Deadline**: exit_lead_minutes (default 15) before the next settlement. The
  day-trading "close". Pure-intraday positions must be flat by this time.
- **Market state** (`market_state`): one of A/B/C/D/N from `scoring.py`,
  classifying the funding/OI/LS microstructure. Drives the daytrade direction
  gate. See ADR-0002.
- **DBS** (`dbs`): directional bias score in [-1, 1] from `scoring.py`.
- **OI delta** (`oi_delta`): % change in open interest between scanner
  snapshots. Positive = OI increasing.
- **L/S ratio** (`ls_ratio`): long/short account ratio. `lsr_deviation` is its
  z-score.
- **Depth** (`depth_bid`/`depth_ask`): orderbook size within 0.5% of best
  bid/ask, used for liquidity/slippage checks.
- **Score** (`score`): composite 0-100 scanner score. `>= 45` is the existing
  entry gate.
- **Cost model**: fees + volatility-scaled slippage + optional funding cost.
  Every backtest and paper fill applies it.
- **Regime gate**: the scanner-field filter that decides which directions are
  allowed for a symbol at a given time.

## Active decisions

1. Session boundary = funding settlement 00/08/16 UTC (ADR-0001).
2. Shorting allowed only in market state C (positive-funding exhaustion fade);
   long fade only in D; momentum breakout in A/B/N with technical confirmation
   (ADR-0002).
3. Pure intraday first: flat by settlement deadline, no cross-settlement carry
   in v1 (ADR-0003).
4. Two-tier symbol universe: full 527-pair 30-minute scanner regime view plus a
   small high-liquidity intraday bar pool (ADR-0004).

## Boundaries

- Do not modify `trading_bot/autotrade.py`, the running server, or any API key.
- Reuse existing scanner thresholds (`score >= 45`, `om-ex`, `fr-pos`, ADX 20,
  EMA 50, 2xATR stop, 4xATR target). Do not invent new ones.
- All new work is paper-first. No live orders until the user approves.
