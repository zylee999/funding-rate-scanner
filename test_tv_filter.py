import tv_filter


def test_to_tv_symbol_maps_binance_symbol():
    assert tv_filter.to_tv_symbol("BTCUSDT") == "BINANCE:BTCUSDT"


def test_evaluate_tv_row_accepts_healthy_trend():
    ok, reasons = tv_filter.evaluate_tv_row(
        "BTCUSDT",
        {"RSI": 62.0, "ADX": 28.0, "Perf.1M": 8.0},
    )
    assert ok and reasons == []


def test_evaluate_tv_row_rejects_overbought():
    ok, reasons = tv_filter.evaluate_tv_row(
        "BTCUSDT",
        {"RSI": 78.0, "ADX": 28.0, "Perf.1M": 8.0},
    )
    assert not ok and any("overbought" in r for r in reasons)


def test_apply_trend_filter_fails_open_when_tv_unavailable(monkeypatch):
    monkeypatch.setattr(tv_filter, "fetch_tv_rows", lambda symbols: {})
    candidates = [
        {"symbol": "BTCUSDT", "mode": "trend", "score": 60},
    ]

    filtered = tv_filter.apply_trend_filter(candidates)

    assert len(filtered) == 1
    assert filtered[0]["tv_status"] == "skipped"


def test_apply_trend_filter_rejects_weak_tv_row(monkeypatch):
    monkeypatch.setattr(
        tv_filter,
        "fetch_tv_rows",
        lambda symbols: {
            "BINANCE:BTCUSDT": {"RSI": 55.0, "ADX": 15.0, "Perf.1M": 8.0}
        },
    )
    candidates = [
        {"symbol": "BTCUSDT", "mode": "trend", "score": 60},
    ]

    filtered = tv_filter.apply_trend_filter(candidates)

    assert filtered == []
