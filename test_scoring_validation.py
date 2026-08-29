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


def test_calculate_score_handles_extreme_negative_oi_zscore():
    # A large negative OI z-score used to overflow math.exp(-dOI) and abort
    # the whole scan_worker run via its history fallback.
    score, state, dbs = scoring.calculate_score(
        funding_rate=0.001,
        oi_mc_ratio=2.0,
        ls_ratio=2.0,
        countdown_sec=3600,
        volume_24h=1_000_000.0,
        max_volume=10_000_000.0,
        oi_zscore=-1000.0,
        lsr_deviation=0.0,
    )
    assert isinstance(score, float)
    assert state in {"A", "B", "C", "D", "N"}
    assert -1.0 <= dbs <= 1.0
