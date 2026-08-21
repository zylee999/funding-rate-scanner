from daytrade.bars import Bar
from daytrade.config import TradingConfig
from daytrade.regime import policy_for
from daytrade.strategies import evaluate, orb_breakout, orb_fade, taylor


def _ind(atr_pct=0.01, adx=25.0, ema=100.0, er=0.8):
    return {"atr_pct": atr_pct, "adx": adx, "ema": ema, "er": er}


def test_orb_breakout_long():
    cfg = TradingConfig()
    sig = orb_breakout(
        "BTCUSDT", 100.0, 99.0, 101.0, policy_for("N"), cfg, _ind(), 1
    )
    assert sig is not None
    assert sig.side == "long" and sig.kind == "orb_breakout"
    assert sig.stop < sig.entry < sig.target


def test_orb_fade_short_in_c_state():
    cfg = TradingConfig()
    sig = orb_fade(
        "BTCUSDT", 100.0, 99.0, 101.0, policy_for("C"), cfg, _ind(er=0.2), 1
    )
    assert sig is not None
    assert sig.side == "short" and sig.kind == "orb_fade"
    assert sig.target < sig.entry < sig.stop


def test_orb_fade_rejects_trend_regime():
    cfg = TradingConfig()
    sig = orb_fade(
        "BTCUSDT", 100.0, 99.0, 101.0, policy_for("C"), cfg, _ind(er=0.8), 1
    )
    assert sig is None


def test_taylor_long_buy_day():
    cfg = TradingConfig()
    sig = taylor(
        "BTCUSDT",
        prior_open=99.0, prior_high=105.0, prior_low=98.0, prior_close=104.0,
        current_open=103.0, current_low=98.0, current_high=103.0,
        policy=policy_for("D"), cfg=cfg, ind=_ind(), ts=1,
    )
    assert sig is not None
    assert sig.side == "long" and sig.kind == "taylor"
    assert sig.target == 105.0


def test_evaluate_prefers_fade_in_c_state():
    cfg = TradingConfig()
    or_bars = [Bar(0, 100.0, 100.0, 100.0, 100.0)]
    bars = [
        Bar(0, 100.0, 100.0, 100.0, 100.0),
        Bar(1, 100.0, 102.0, 99.0, 101.0),
    ]
    sig = evaluate(
        "BTCUSDT", "C", or_bars, bars, [], policy_for("C"), cfg, _ind(er=0.2), 1
    )
    assert sig is not None
    assert sig.kind == "orb_fade"
