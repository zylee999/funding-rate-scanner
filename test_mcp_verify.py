from trading_bot import mcp_verify


def _live(**overrides):
    data = {
        "source": "rest",
        "symbol": "TESTUSDT",
        "price": 1.0,
        "mark_price": 1.0,
        "funding_rate": 0.0001,
        "open_interest_contracts": 1_000_000,
        "open_interest_usd": 1_000_000,
        "quote_volume_24h": 5_000_000,
        "volume_24h": 5_000_000,
        "price_change_pct_24h": -2.0,
        "depth_usd": 50_000,
        "spread_pct": 0.0005,
        "best_bid": 0.9995,
        "best_ask": 1.0005,
    }
    data.update(overrides)
    return data


def _candidate():
    return {"symbol": "TESTUSDT", "funding": 0.0001}


def _scanner():
    return {
        "mark_price": 1.0,
        "price_change_pct": -2.0,
        "volume_24h": 5_000_000,
        "open_interest_usd": 1_000_000,
    }


def test_verify_passes_when_data_matches(monkeypatch):
    monkeypatch.setattr(mcp_verify, "fetch_live", lambda symbol: _live())
    ok, reason, details = mcp_verify.verify_candidate(_candidate(), _scanner())
    assert ok
    assert details["source"] == "rest"
    assert "verified" in reason


def test_verify_rejects_stale_price(monkeypatch):
    monkeypatch.setattr(mcp_verify, "fetch_live", lambda symbol: _live(price=1.2))
    ok, reason, _ = mcp_verify.verify_candidate(_candidate(), _scanner())
    assert not ok
    assert "price moved" in reason


def test_verify_rejects_funding_flip(monkeypatch):
    monkeypatch.setattr(
        mcp_verify, "fetch_live", lambda symbol: _live(funding_rate=0.002)
    )
    ok, reason, _ = mcp_verify.verify_candidate(_candidate(), _scanner())
    assert not ok
    assert "funding" in reason


def test_verify_rejects_stale_24h_change(monkeypatch):
    monkeypatch.setattr(
        mcp_verify, "fetch_live", lambda symbol: _live(price_change_pct_24h=-8.0)
    )
    ok, reason, _ = mcp_verify.verify_candidate(_candidate(), _scanner())
    assert not ok
    assert "24h change" in reason


def test_verify_rejects_volume_drift(monkeypatch):
    monkeypatch.setattr(
        mcp_verify, "fetch_live", lambda symbol: _live(quote_volume_24h=15_000_000)
    )
    ok, reason, _ = mcp_verify.verify_candidate(_candidate(), _scanner())
    assert not ok
    assert "volume" in reason


def test_verify_rejects_oi_drift(monkeypatch):
    monkeypatch.setattr(
        mcp_verify, "fetch_live", lambda symbol: _live(open_interest_contracts=3_000_000)
    )
    ok, reason, _ = mcp_verify.verify_candidate(_candidate(), _scanner())
    assert not ok
    assert "OI" in reason


def test_verify_rejects_low_oi_usd(monkeypatch):
    monkeypatch.setattr(
        mcp_verify, "fetch_live", lambda symbol: _live(open_interest_usd=100)
    )
    ok, reason, _ = mcp_verify.verify_candidate(_candidate(), _scanner())
    assert not ok
    assert "OI USD" in reason


def test_verify_rejects_thin_book(monkeypatch):
    monkeypatch.setattr(mcp_verify, "fetch_live", lambda symbol: _live(depth_usd=100))
    ok, reason, _ = mcp_verify.verify_candidate(_candidate(), _scanner())
    assert not ok
    assert "depth" in reason


def test_verify_rejects_wide_spread(monkeypatch):
    monkeypatch.setattr(
        mcp_verify, "fetch_live", lambda symbol: _live(spread_pct=0.03)
    )
    ok, reason, _ = mcp_verify.verify_candidate(_candidate(), _scanner())
    assert not ok
    assert "spread" in reason


def test_verify_fails_closed_when_no_live_data(monkeypatch):
    monkeypatch.setattr(mcp_verify, "fetch_live", lambda symbol: None)
    ok, reason, _ = mcp_verify.verify_candidate(_candidate(), _scanner())
    assert not ok
    assert reason == "authoritative data unavailable"
