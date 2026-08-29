"""Regression: the scan_worker exception-fallback path must stamp ``scanned_at``
with the snapshot's REAL scan time (from the ``scans`` table), not the fallback
emission time, so autotrade's ``SCAN_MAX_AGE_MIN`` freshness gate can block an
old DB snapshot instead of it being laundered to "fresh".
"""
import datetime
from datetime import timezone

import history
from trading_bot import autotrade


def test_scan_time_to_epoch_parses_utc_iso():
    raw = "2026-08-29T01:00:00.123456+00:00"
    expected = datetime.datetime.fromisoformat(raw).timestamp()
    assert history.scan_time_to_epoch(raw) == expected


def test_scan_time_to_epoch_expired_sentinels():
    # Missing/unparseable scan time -> 0.0 (epoch 0), which the freshness
    # gate reads as maximally stale instead of fresh.
    assert history.scan_time_to_epoch(None) == 0.0
    assert history.scan_time_to_epoch("") == 0.0
    assert history.scan_time_to_epoch("not-a-date") == 0.0


def test_get_latest_snapshot_carries_real_scan_time(tmp_path, monkeypatch):
    db = tmp_path / "history_test.db"
    monkeypatch.setattr(history, "DB_PATH", db)
    coin = {
        "symbol": "BTCUSDT",
        "funding_rate": 0.0001,
        "funding_rate_pct": 0.01,
        "mark_price": 100.0,
        "open_interest_usd": 1_000_000.0,
        "oi_mc_ratio": 0.1,
        "volume_24h": 100_000_000.0,
        "price_change_pct": 1.0,
        "ls_ratio": 1.0,
        "market_cap": 10_000_000.0,
        "score": 50.0,
        "countdown_sec": 3600,
        "apr": 10.0,
        "mc_source": "TEST",
        "market_state": "A",
        "dbs": 0.0,
        "oi_delta": None,
    }
    history.save_scan([coin])

    snap = history.get_latest_snapshot()
    assert snap and snap[0]["symbol"] == "BTCUSDT"
    raw_ts = snap[0].get("scanned_at")
    assert raw_ts, "snapshot row must carry the real scans.scanned_at"
    epoch = history.scan_time_to_epoch(raw_ts)
    now = datetime.datetime.now(timezone.utc).timestamp()
    # Real batch scan time: recent, not 0.0, and not a future emission stamp.
    assert epoch > 0
    assert now - 60 <= epoch <= now + 1


def test_old_snapshot_epoch_blocked_by_freshness_gate(monkeypatch):
    # Wire the fallback's time source into autotrade's gate: an old snapshot
    # epoch must be rejected, a fresh one accepted.
    monkeypatch.setattr(autotrade, "SCAN_MAX_AGE_MIN", 30)
    now = 1_000_000.0
    old_iso = datetime.datetime.fromtimestamp(
        now - 7200, timezone.utc
    ).isoformat()
    assert autotrade.scan_freshness_reason(
        {"scanned_at": history.scan_time_to_epoch(old_iso)}, now=now
    ) is not None
    fresh_iso = datetime.datetime.fromtimestamp(
        now - 60, timezone.utc
    ).isoformat()
    assert autotrade.scan_freshness_reason(
        {"scanned_at": history.scan_time_to_epoch(fresh_iso)}, now=now
    ) is None
