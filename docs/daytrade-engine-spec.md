# Spec: Funding Scanner day-trade engine

## Problem Statement

The user has a Binance funding-rate scanner that already produces real-time
funding/price and 30-minute microstructure signals (DBS, market state, OI delta,
L/S, depth, score), but no automated intraday trading. They want a day-trade
automation layer that reuses the scanner's signals while following Kaufman's
day-trading discipline (cost-aware, close-by-deadline, volatility-scaled).

## Solution

A new, independent `daytrade/` package that:

- Collects and stores 5m klines for a small liquid universe.
- Defines intraday sessions by funding settlement times.
- Generates ORB breakout/fade and Taylor-style signals, gated by the scanner's
  market state and technical confirmation.
- Applies a full cost model (fees + slippage + incidental funding).
- Backtests the strategy against real klines plus the scanner's historical
  snapshots, then paper-trades with a journal.
- Never touches the production autotrade bot or any API key.

## User Stories

1. As a trader, I want the engine to pull the scanner's latest rows, so that my
   signals use the same funding/OI/LS/score data as the dashboard.
2. As a trader, I want intraday sessions bounded by funding settlement, so that
   every position has a hard close deadline.
3. As a trader, I want ORB breakout signals gated by market state and ADX/EMA,
   so that I do not fade a strong momentum move.
4. As a trader, I want ORB fade signals only in C/D states, so that funding
   exhaustion is the entry thesis.
5. As a trader, I want every simulated fill to include fees and volatility
   scaled slippage, so that my results are not inflated.
6. As a trader, I want a backtest that replays klines against historical scanner
   snapshots, so that I can see whether the regime gate actually helps.
7. As a trader, I want a paper-trading loop with a persistent journal, so that
   I can review every simulated trade before going live.
8. As a trader, I want a CLI to collect klines, run a backtest, run paper mode,
   and read the journal, so that I can operate it without a GUI.

## Implementation Decisions

- New `daytrade/` package inside the existing repo; no changes to scanner
  runtime modules.
- Session = settlement boundary + 8h; opening range 30 min; deadline 15 min
  before settlement (ADR-0001).
- Direction gate follows market state A/B/C/D/N (ADR-0002).
- Pure intraday v1; cross-settlement carry is out of scope (ADR-0003).
- Two-tier universe: full scanner view + small intraday pool (ADR-0004).
- Cost model: taker fee 0.05%/side, slippage = max(0.05%, 0.1 x ATR%), and
  funding cost only when a position crosses settlement.
- Stop = max(2 x ATR, 5%), target = max(4 x ATR, 8%), matching the existing bot.
- The engine reuses the scanner's `score >= 45`, `fr-pos` (|funding| >= 0.5%),
  and `om-ex` (OI/MC >= 200%) thresholds; it does not invent new ones.
- Data stores: `daytrade_state.db` for klines and the paper journal; read-only
  access to `funding_history.db` for regime snapshots.

## Testing Decisions

Tests exercise public behavior only, at these seams:

- `daytrade.session`: settlement/session math, opening range, deadline.
- `daytrade.indicators`: EMA, ATR, ADX, efficiency ratio against known values.
- `daytrade.cost_model`: round-trip cost and funding-sign handling.
- `daytrade.regime`: state policy matrix and qualification gates.
- `daytrade.strategies`: ORB breakout, fade, and Taylor signals from synthetic
  bars.
- `daytrade.backtest`: a synthetic replay produces trades and applies costs.

Tests use fixtures and known-good literals, never live network calls. Run with
`python3 -m pytest tests -q` from the repo root.

## Out of Scope

- Live order execution and any API-key usage.
- Cross-settlement funding carry (hybrid mode).
- Full 527-symbol bar-level collection.
- Modifying `trading_bot/autotrade.py`, the server, or the dashboard.

## Further Notes

The first vertical slice ends at a working paper/backtest loop with tests. Live
execution is a separate future ticket gated on user approval after paper
validation.
