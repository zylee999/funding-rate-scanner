# ADR-0002: Direction gate follows market state A/B/C/D/N

## Status

Accepted (2026-08-14).

## Context

The funding-fade edge is asymmetric: positive funding extremes reward short
fades, negative extremes reward long fades, and momentum regimes punish fading.
The scanner already classifies this as market state A/B/C/D/N.

## Decision

The daytrade engine uses `market_state` as the direction gate:

- A (strong long drive): long allowed, short forbidden.
- B (short hedging): short allowed, long forbidden.
- C (long exhaustion): short fade allowed, long forbidden.
- D (short exhaustion): long fade allowed, short forbidden.
- N (neutral): breakout entries allowed in either direction only with technical
  confirmation (ADX >= 20 and price vs EMA 50); no directional fade.

Short entries are paper-only until validated for at least three days.

## Consequences

- The engine needs a dual-side execution path even though the production
  `autotrade.py` stays long-only.
- Short-side risk is squeeze risk, so short positions use the minimum tier and
  the same 2xATR stop discipline.
