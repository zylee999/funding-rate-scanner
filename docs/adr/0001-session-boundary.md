# ADR-0001: Intraday session boundary is the funding settlement time

## Status

Accepted (2026-08-14).

## Context

Crypto perpetuals trade 24/7 with no natural open/close. Kaufman's day-trading
framework requires an "opening range" and a hard close deadline. The scanner's
core signal is the funding settlement, which happens every 8 hours at
00:00 / 08:00 / 16:00 UTC.

## Decision

The daytrade engine defines a session as the 8-hour window between consecutive
settlements:

- Opening range = first 30 minutes after a settlement.
- Deadline = 15 minutes before the next settlement.
- Positions opened in a session must be flat by the session deadline.

The daily loss circuit breaker remains on the natural UTC calendar day; it is
independent of sessions.

## Consequences

- Up to three intraday sessions per symbol per calendar day.
- The scanner's `countdown_sec`/`next_funding_time` fields map directly to the
  session deadline.
- Backtests and paper fills must be aware of the deadline to stay realistic.
