from daytrade.config import CostConfig
from daytrade.cost_model import CostModel


def test_long_round_trip_pays_fees():
    cost = CostModel(CostConfig(taker_fee=0.0005, slippage_min=0.0005, slippage_vol_mult=0.1))
    pnl = cost.realized_pnl("long", 1.0, 100.0, 110.0, atr_pct=0.0)
    assert 9.7 < pnl < 10.0


def test_short_round_trip_profits_on_decline():
    cost = CostModel(CostConfig(taker_fee=0.0005, slippage_min=0.0005, slippage_vol_mult=0.1))
    pnl = cost.realized_pnl("short", 1.0, 110.0, 100.0, atr_pct=0.0)
    assert 9.7 < pnl < 10.0


def test_funding_sign():
    cost = CostModel()
    long_flat = cost.realized_pnl("long", 1.0, 100.0, 100.0, atr_pct=0.0, funding_rate=0.0)
    long_funded = cost.realized_pnl("long", 1.0, 100.0, 100.0, atr_pct=0.0, funding_rate=0.01)
    assert long_funded < long_flat

    short_flat = cost.realized_pnl("short", 1.0, 100.0, 100.0, atr_pct=0.0, funding_rate=0.0)
    short_funded = cost.realized_pnl("short", 1.0, 100.0, 100.0, atr_pct=0.0, funding_rate=0.01)
    assert short_funded > short_flat
