# ADR-0003: Pure intraday before funding-carry hybrid

## Status

Accepted (2026-08-14).

## Context

Two possible profit sources exist: price movement within a session, and the
funding payment received when holding across settlement. Mixing them makes the
cost model, risk model, and backtest ambiguous.

## Decision

v1 implements pure intraday only: positions are flat by the session deadline
and never intentionally held across settlement. Funding rate is used as a
direction/crowding filter and as a cost term when a position is forced to cross
a boundary, but not as a carry strategy.

## Consequences

- Cleaner cost model (fees + slippage, plus incidental funding only).
- The paper journal records the hypothetical cross-settlement PnL so the hybrid
  mode can be evaluated later without changing the engine.
- The cross-settlement hybrid is explicitly out of scope for v1.
