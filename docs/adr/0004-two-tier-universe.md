# ADR-0004: Two-tier symbol universe

## Status

Accepted (2026-08-14).

## Context

The scanner covers ~527 symbols at 30-minute granularity, but bar-level
intraday trading only makes sense on liquid, volatile markets where costs stay
small relative to range.

## Decision

- Tier 1: the existing full-scanner 30-minute view (no change).
- Tier 2: a small intraday bar pool of ~10 high-liquidity majors by default,
  expandable to top-20-30 by `score`/volume.
- When a symbol in Tier 1 hits an extreme marker (`om-ex` or `fr-pos`), it can
  be temporarily promoted into Tier 2 for 24 hours.

## Consequences

- Kline collection, WebSocket subscriptions, and REST limits stay bounded.
- Most illiquid-pair slippage is excluded by construction.
- The promotion rule is a small later increment, not part of the first slice.
