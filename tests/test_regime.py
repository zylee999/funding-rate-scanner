from daytrade.config import TradingConfig
from daytrade.regime import (
    is_fr_extreme,
    is_oi_extreme,
    policy_for,
    qualify,
)


def test_policy_matrix():
    assert policy_for("A").long_ok and not policy_for("A").short_ok
    assert policy_for("B").short_ok and not policy_for("B").long_ok
    assert policy_for("C").fade_short
    assert policy_for("D").fade_long
    assert policy_for("N").long_ok and policy_for("N").short_ok
    assert policy_for(None).long_ok


def _row(**overrides):
    row = {
        "symbol": "BTCUSDT",
        "score": 60.0,
        "funding_rate": 0.001,
        "price_change_pct": 1.0,
        "market_cap": 1_000_000.0,
        "volume_24h": 1_000_000_000.0,
        "ls_ratio": 2.0,
        "oi_delta": 0.01,
        "oi_mc_ratio": 1.0,
    }
    row.update(overrides)
    return row


def test_qualify_passes():
    assert qualify(_row(), TradingConfig())[0] is True


def test_qualify_ignores_funding_score_for_momentum():
    # A low scanner score and extreme positive funding should no longer gate an
    # intraday momentum strategy; funding direction is handled by policy_for().
    ok, reasons = qualify(
        _row(score=10.0, funding_rate=0.01, volume_24h=1_000_000_000.0),
        TradingConfig(),
    )
    assert ok and "score below gate" not in reasons


def test_qualify_fails_on_market_cap():
    ok, reasons = qualify(_row(market_cap=100.0), TradingConfig())
    assert not ok and "market cap below gate" in reasons


def test_qualify_fails_on_oi_divergence():
    ok, reasons = qualify(_row(oi_delta=-0.1, price_change_pct=2.0), TradingConfig())
    assert not ok and "OI divergence" in reasons


def test_extreme_markers():
    cfg = TradingConfig()
    assert is_fr_extreme(_row(funding_rate=0.006), cfg)
    assert is_oi_extreme(_row(oi_mc_ratio=2.5), cfg)
