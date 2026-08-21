# 02 — Scanner regime gate

**What to build:** read the scanner's latest rows and turn them into a
qualification + direction decision per symbol.

**Blocked by:** None — can start immediately.

**Status:** ready-for-agent

- [ ] Scanner rows load from the local API with a JSON file fallback.
- [ ] A/B/C/D/N state maps to allowed directions per ADR-0002.
- [ ] `score`, market cap, 24h change, L/S, and OI-divergence gates are applied.
