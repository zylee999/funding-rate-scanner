import asyncio
import json

import async_worker
import scoring


async def _fake_symbols(session):
    return ["BTCUSDT"]


async def _fake_premium(session):
    return {
        "BTCUSDT": {
            "markPrice": "100",
            "lastFundingRate": "0.001",
            "nextFundingTime": "0",
        }
    }


async def _fake_tickers(session):
    return {
        "BTCUSDT": {
            "quoteVolume": "1000",
            "priceChangePercent": "1",
        }
    }


async def _fake_mc_coinpaprika(session):
    return {"BTCUSDT": 1000000.0}


async def _fake_mc_coingecko(session, symbols):
    return {}


async def _fake_oi(session, symbol, sem):
    return symbol, 1000.0


async def _fake_ls(session, symbol, sem):
    return symbol, 1.0


async def _fake_depth(session, symbol, sem):
    return symbol, {"bid_depth_0_5pct": 5000.0, "ask_depth_0_5pct": 5000.0}


def test_scan_async_exposes_numeric_score_state_and_dbs(monkeypatch):
    monkeypatch.setattr(async_worker, "fetch_symbols", _fake_symbols)
    monkeypatch.setattr(async_worker, "fetch_premium", _fake_premium)
    monkeypatch.setattr(async_worker, "fetch_tickers", _fake_tickers)
    monkeypatch.setattr(async_worker, "fetch_mc_coinpaprika", _fake_mc_coinpaprika)
    monkeypatch.setattr(async_worker, "fetch_mc_coingecko", _fake_mc_coingecko)
    monkeypatch.setattr(async_worker, "fetch_oi", _fake_oi)
    monkeypatch.setattr(async_worker, "fetch_ls", _fake_ls)
    monkeypatch.setattr(async_worker, "fetch_depth", _fake_depth)
    monkeypatch.setattr(scoring, "get_oi_deltas", lambda symbols: {})

    import alerts
    import binance_announcements
    import history

    monkeypatch.setattr(history, "save_scan", lambda data: 1)
    monkeypatch.setattr(history, "get_oi_zscore", lambda symbol, current_oi: 0.0)
    monkeypatch.setattr(history, "get_lsr_deviation", lambda symbol, current_lsr: 0.0)
    monkeypatch.setattr(alerts, "check_and_alert", lambda data: [])
    monkeypatch.setattr(binance_announcements, "build_announcement_map", lambda: {})
    monkeypatch.setattr(
        binance_announcements,
        "apply_announcements",
        lambda rows, announcement_map: None,
    )

    output = asyncio.run(async_worker.scan_async())
    rows = json.loads(output)

    assert len(rows) == 1
    assert isinstance(rows[0]["score"], (int, float))
    assert rows[0]["market_state"] in {"A", "B", "C", "D", "N"}
    assert isinstance(rows[0]["dbs"], (int, float))
