from datetime import datetime, timedelta, timezone

from daytrade.backtest import RegimeSeries, simulate, summarize
from daytrade.bars import Bar
from daytrade.config import CostConfig, SessionConfig, TradingConfig
from daytrade.cost_model import CostModel
from daytrade.session import to_ms


def _bars_from_closes(closes):
    start = datetime(2026, 8, 14, 8, 0, tzinfo=timezone.utc)
    bars = []
    for i, close in enumerate(closes):
        ts = to_ms(start + timedelta(minutes=5 * i))
        bars.append(Bar(ts=ts, open=close, high=close, low=close, close=close))
    return bars


def test_simulate_opens_and_closes_with_costs():
    cfg = TradingConfig(adx_min=0.0, entry_bps=0.0, atr_period=2, ema_period=2)
    scfg = SessionConfig()
    cost = CostModel(CostConfig(taker_fee=0.0005, slippage_min=0.0005, slippage_vol_mult=0.1))
    bars = _bars_from_closes([100, 100, 100, 100, 100, 100, 110, 120, 130])
    regime = RegimeSeries([(bars[0].ts, "N")])
    trades, equity = simulate("BTCUSDT", bars, regime, cfg, scfg, cost)

    assert len(trades) >= 1
    assert trades[0]["pnl"] > 0
    assert trades[0]["pnl"] < (trades[0]["exit"] - trades[0]["entry"])
    stats = summarize(trades, equity)
    assert stats["trades"] == len(trades)
    assert stats["profit_factor"] > 0
