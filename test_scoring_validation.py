import scoring


def test_validate_market_data_accepts_reasonable_values():
    ok, reason = scoring.validate_market_data(
        market_cap=10_000_000.0,
        volume_24h=5_000_000.0,
        oi_mc_ratio=0.5,
    )
    assert ok and reason == ""


def test_validate_market_data_flags_missing_market_cap():
    ok, reason = scoring.validate_market_data(
        market_cap=0.0,
        volume_24h=5_000_000.0,
        oi_mc_ratio=0.5,
    )
    assert not ok and reason == "missing market cap"


def test_validate_market_data_flags_volume_to_mc_anomaly():
    ok, reason = scoring.validate_market_data(
        market_cap=982_642.0,
        volume_24h=987_943_887.0,
        oi_mc_ratio=1.0,
    )
    assert not ok and reason == "market cap inconsistent with 24h volume"


def test_validate_market_data_flags_out_of_range_oi_mc():
    ok, reason = scoring.validate_market_data(
        market_cap=10_000_000.0,
        volume_24h=1_000_000.0,
        oi_mc_ratio=2929.82,
    )
    assert not ok and reason == "oi/mc ratio out of range"
