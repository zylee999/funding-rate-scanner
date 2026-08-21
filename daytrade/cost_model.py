"""Fee, slippage, and funding cost accounting for simulated fills."""
from __future__ import annotations

from .config import CostConfig


class CostModel:
    def __init__(self, cfg: CostConfig | None = None):
        self.cfg = cfg or CostConfig()

    def slippage(self, atr_pct: float) -> float:
        return max(self.cfg.slippage_min, self.cfg.slippage_vol_mult * atr_pct)

    def entry_price(self, side: str, mid: float, atr_pct: float) -> float:
        slip = self.slippage(atr_pct)
        return mid * (1 + slip) if side == "long" else mid * (1 - slip)

    def exit_price(self, side: str, mid: float, atr_pct: float) -> float:
        slip = self.slippage(atr_pct)
        return mid * (1 - slip) if side == "long" else mid * (1 + slip)

    def funding_cost(self, side: str, notional: float, funding_rate: float) -> float:
        sign = 1.0 if side == "long" else -1.0
        return notional * funding_rate * sign

    def realized_pnl(
        self,
        side: str,
        qty: float,
        entry_mid: float,
        exit_mid: float,
        atr_pct: float,
        funding_rate: float = 0.0,
    ) -> float:
        entry_fill = self.entry_price(side, entry_mid, atr_pct)
        exit_fill = self.exit_price(side, exit_mid, atr_pct)
        direction = 1.0 if side == "long" else -1.0

        gross = (exit_fill - entry_fill) * qty * direction
        fees = (entry_fill * qty + exit_fill * qty) * self.cfg.taker_fee
        funding = (
            self.funding_cost(side, entry_fill * qty, funding_rate)
            if self.cfg.use_funding_cost
            else 0.0
        )
        return gross - fees - funding
