from daytrade.bars import Bar
from daytrade.indicators import adx, atr, efficiency_ratio, ema


def test_ema_known_value():
    assert ema([1, 2, 3, 4, 5], 3) == 4.0


def test_atr_known_value():
    bars = [
        Bar(ts=0, open=10, high=10, low=10, close=10),
        Bar(ts=1, open=11, high=12, low=9, close=11),
        Bar(ts=2, open=11, high=13, low=10, close=12),
    ]
    assert atr(bars, 14) == 3.0


def test_efficiency_ratio_clean_trend():
    bars = [
        Bar(ts=i, open=float(i), high=float(i), low=float(i), close=float(i))
        for i in range(1, 17)
    ]
    assert efficiency_ratio(bars, 14) == 1.0


def test_adx_flat_is_zero():
    bars = [
        Bar(ts=i, open=10.0, high=10.0, low=10.0, close=10.0)
        for i in range(40)
    ]
    assert adx(bars, 14) == 0.0
