import sqlite3
from pathlib import Path

import history


def _insert_scan_and_snapshot(conn, scanned_at, value):
    cur = conn.execute(
        "INSERT INTO scans (scanned_at, total_pairs) VALUES (?, 1)",
        (scanned_at,),
    )
    scan_id = cur.lastrowid
    conn.execute(
        """
        INSERT INTO snapshots (scan_id, symbol, open_interest_usd)
        VALUES (?, 'BTCUSDT', ?)
        """,
        (scan_id, value),
    )
    return scan_id


def test_get_symbol_series_uses_most_recent_samples(tmp_path, monkeypatch):
    db_path = tmp_path / "history.db"
    monkeypatch.setattr(history, "DB_PATH", Path(db_path))
    conn = history.init_db()

    _insert_scan_and_snapshot(conn, "2026-01-01T00:00:00+00:00", 1.0)
    _insert_scan_and_snapshot(conn, "2026-01-02T00:00:00+00:00", 2.0)
    _insert_scan_and_snapshot(conn, "2026-01-03T00:00:00+00:00", 3.0)
    conn.commit()
    conn.close()

    values = history.get_symbol_series("BTCUSDT", "open_interest_usd", limit=2)

    assert values == [2.0, 3.0]


def test_get_oi_changes_reads_older_scan_timestamp(tmp_path, monkeypatch):
    db_path = tmp_path / "history.db"
    monkeypatch.setattr(history, "DB_PATH", Path(db_path))
    conn = history.init_db()

    old_id = _insert_scan_and_snapshot(
        conn, "2026-01-03T00:00:00+00:00", 100.0
    )
    new_id = _insert_scan_and_snapshot(
        conn, "2026-01-03T01:00:00+00:00", 150.0
    )
    conn.commit()
    conn.close()

    changes = history.get_oi_changes(["BTCUSDT"], lookback_minutes=60)

    assert changes["BTCUSDT"] == 0.5
