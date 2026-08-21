# 03 — ORB/fade/Taylor signals and cost model

**What to build:** intraday signals from bars plus a full cost model for fills.

**Blocked by:** 01 (needs session and bars), 02 (needs direction gate).

**Status:** ready-for-agent

- [ ] ORB breakout emits a signal with entry/stop/target.
- [ ] ORB fade emits a signal only when the regime allows it.
- [ ] Taylor lower-open pattern emits a long signal with a prior-session target.
- [ ] Fees and volatility-scaled slippage are applied to entry and exit fills.
