#!/usr/bin/env python3
"""
Historical funding rate tracker using SQLite.
Every scan appends a snapshot so you can chart rate evolution,
spot regime changes, and backtest strategies.
"""
import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

WORKDIR = Path(__file__).parent
DB_PATH = WORKDIR / "funding_history.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scanned_at TEXT NOT NULL,
    total_pairs INTEGER
);

CREATE TABLE IF NOT EXISTS snapshots (
    scan_id INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    funding_rate REAL,
    funding_rate_pct REAL,
    mark_price REAL,
    open_interest_usd REAL,
    oi_mc_ratio REAL,
    volume_24h REAL,
    price_change_pct REAL,
    ls_ratio REAL,
    market_cap REAL,
    score REAL,
    countdown_sec INTEGER,
    apr REAL,
    mc_source TEXT,
    market_state TEXT,
    dbs REAL,
    oi_delta REAL,
    FOREIGN KEY (scan_id) REFERENCES scans(id),
    UNIQUE(scan_id, symbol)
);

CREATE INDEX IF NOT EXISTS idx_snapshots_symbol ON snapshots(symbol);
CREATE INDEX IF NOT EXISTS idx_snapshots_scan ON snapshots(scan_id);
CREATE INDEX IF NOT EXISTS idx_scans_at ON scans(scanned_at);
"""


def init_db():
    """Create tables if they don't exist."""
    conn = sqlite3.connect(str(DB_PATH))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(snapshots)")}
    migrations = [
        ("market_state", "ALTER TABLE snapshots ADD COLUMN market_state TEXT"),
        ("dbs", "ALTER TABLE snapshots ADD COLUMN dbs REAL"),
        ("oi_delta", "ALTER TABLE snapshots ADD COLUMN oi_delta REAL"),
    ]
    for col, ddl in migrations:
        if col not in cols:
            conn.execute(ddl)
    conn.commit()
    return conn


def save_scan(data: list[dict]) -> int:
    """Save a batch of scan results. Returns the scan_id."""
    conn = init_db()
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute("INSERT INTO scans (scanned_at, total_pairs) VALUES (?, ?)",
                       (now, len(data)))
    scan_id = cur.lastrowid

    rows = []
    for coin in data:
        rows.append((
            scan_id,
            coin.get("symbol", ""),
            coin.get("funding_rate"),
            coin.get("funding_rate_pct"),
            coin.get("mark_price"),
            coin.get("open_interest_usd"),
            coin.get("oi_mc_ratio"),
            coin.get("volume_24h"),
            coin.get("price_change_pct"),
            coin.get("ls_ratio"),
            coin.get("market_cap"),
            coin.get("score"),
            coin.get("countdown_sec"),
            coin.get("apr"),
            coin.get("mc_source", ""),
            coin.get("market_state", "N"),
            coin.get("dbs"),
            coin.get("oi_delta"),
        ))

    conn.executemany("""
        INSERT OR REPLACE INTO snapshots
        (scan_id, symbol, funding_rate, funding_rate_pct, mark_price,
         open_interest_usd, oi_mc_ratio, volume_24h, price_change_pct,
         ls_ratio, market_cap, score, countdown_sec, apr, mc_source,
         market_state, dbs, oi_delta)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, rows)
    conn.commit()
    conn.close()
    return scan_id


def get_symbol_history(symbol: str, limit: int = 100) -> list[dict]:
    """Get funding rate history for a specific symbol."""
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute("""
        SELECT s.scanned_at, sn.funding_rate, sn.funding_rate_pct,
               sn.oi_mc_ratio, sn.score, sn.mark_price, sn.ls_ratio, sn.apr
        FROM snapshots sn
        JOIN scans s ON sn.scan_id = s.id
        WHERE sn.symbol = ?
        ORDER BY s.scanned_at DESC
        LIMIT ?
    """, (symbol, limit)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def scan_time_to_epoch(raw) -> float:
    """Parse a ``scans.scanned_at`` ISO timestamp into epoch seconds.

    Returns 0.0 when the timestamp is missing or unparseable. A zero epoch
    makes the row look maximally old to autotrade's freshness gate, so an
    unknown snapshot time can never be misread as fresh.
    """
    if not raw:
        return 0.0
    try:
        return datetime.fromisoformat(str(raw)).timestamp()
    except (TypeError, ValueError):
        return 0.0


def get_latest_snapshot() -> list[dict]:
    """Get the most recent scan results (for the dashboard).

    Each row also carries ``scanned_at`` — the batch's REAL scan time from the
    ``scans`` table — so consumers (e.g. the scan_worker fallback) can judge
    how old the snapshot actually is instead of stamping it with now.
    """
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    latest = conn.execute(
        "SELECT id FROM scans ORDER BY scanned_at DESC LIMIT 1"
    ).fetchone()
    if not latest:
        conn.close()
        return []
    rows = conn.execute("""
        SELECT sn.*, s.scanned_at AS scanned_at FROM snapshots sn
        JOIN scans s ON sn.scan_id = s.id
        WHERE sn.scan_id = ?
        ORDER BY sn.score DESC
    """, (latest["id"],)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_extreme_events(min_abs_rate: float = 0.005, min_oi_mc: float = 1.0, limit: int = 50) -> list[dict]:
    """Find historical extreme funding events."""
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute("""
        SELECT s.scanned_at, sn.symbol, sn.funding_rate, sn.oi_mc_ratio, sn.score
        FROM snapshots sn
        JOIN scans s ON sn.scan_id = s.id
        WHERE ABS(sn.funding_rate) >= ? AND sn.oi_mc_ratio >= ?
        ORDER BY s.scanned_at DESC
        LIMIT ?
    """, (min_abs_rate, min_oi_mc, limit)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def cleanup_old_data(days: int = 30):
    """Delete scans older than N days to keep DB size manageable."""
    conn = sqlite3.connect(str(DB_PATH))
    cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
    old_ids = conn.execute(
        "SELECT id FROM scans WHERE scanned_at < datetime(?, 'unixepoch')",
        (cutoff,)
    ).fetchall()
    if old_ids:
        for (sid,) in old_ids:
            conn.execute("DELETE FROM snapshots WHERE scan_id = ?", (sid,))
        conn.execute("DELETE FROM scans WHERE id IN (SELECT id FROM scans WHERE scanned_at < datetime(?, 'unixepoch'))", (cutoff,))
    conn.commit()
    conn.close()


def get_oi_changes(symbols: list[str] = None, lookback_minutes: int = 60) -> dict[str, float]:
    """Get OI change over a longer lookback window (default 1 hour).
    Returns {symbol: oi_change_pct} where positive = OI increasing.
    """
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row

    # Get latest scan
    latest = conn.execute(
        "SELECT id, scanned_at FROM scans ORDER BY scanned_at DESC LIMIT 1"
    ).fetchone()

    if latest is None:
        conn.close()
        return {}

    scan_new = latest["id"]
    # Find a scan at least lookback_minutes before the latest scan
    # Use julianday for correct timestamp comparison (avoids 'T' vs ' ' lexicographic bug)
    older = conn.execute(
        "SELECT id, scanned_at FROM scans WHERE julianday(scanned_at) <= julianday(?, ?) ORDER BY julianday(scanned_at) DESC LIMIT 1",
        (latest["scanned_at"], f"-{lookback_minutes} minutes")
    ).fetchone()

    if older is None:
        # Fallback: use the immediately previous scan
        older = conn.execute(
            "SELECT id, scanned_at FROM scans WHERE id < ? ORDER BY id DESC LIMIT 1",
            (scan_new,)
        ).fetchone()

    if older is None:
        conn.close()
        return {}

    scan_old = older["id"]

    # Ignore noise when the two snapshots are too close together.
    try:
        latest_raw = latest["scanned_at"]
        old_raw = older["scanned_at"]
        latest_str = latest_raw.replace("Z", "+00:00") if isinstance(latest_raw, str) else str(latest_raw)
        old_str = old_raw.replace("Z", "+00:00") if isinstance(old_raw, str) else str(old_raw)
        latest_dt = datetime.fromisoformat(latest_str)
        old_dt = datetime.fromisoformat(old_str)
        if (latest_dt - old_dt).total_seconds() < 900:
            conn.close()
            return {}
    except Exception:
        pass

    query = """
        SELECT s1.symbol, s1.open_interest_usd AS oi_old, s2.open_interest_usd AS oi_new
        FROM snapshots s1
        LEFT JOIN snapshots s2 ON s1.symbol = s2.symbol AND s2.scan_id = ?
        WHERE s1.scan_id = ?
    """
    params = [scan_new, scan_old]
    if symbols:
        placeholders = ",".join("?" * len(symbols))
        query += f" AND s1.symbol IN ({placeholders})"
        params = [scan_new, scan_old] + symbols

    rows = conn.execute(query, params).fetchall()
    conn.close()

    result = {}
    for r in rows:
        if r["oi_old"] and r["oi_old"] > 0 and r["oi_new"]:
            delta = (r["oi_new"] - r["oi_old"]) / r["oi_old"]
            result[r["symbol"]] = round(delta, 4)
        else:
            result[r["symbol"]] = 0.0

    return result


def get_oi_delta(symbol: str) -> float:
    """Get OI change for a single symbol between last two scans."""
    changes = get_oi_changes([symbol])
    return changes.get(symbol, 0.0)



# ── DBS support: historical series for z-scores ─────────────
def get_symbol_series(symbol: str, field: str = "open_interest_usd", limit: int = 50) -> list[float]:
    """Get a time series of a numeric field for one symbol (oldest → newest)."""
    conn = sqlite3.connect(str(DB_PATH))
    rows = conn.execute(
        f"""
        SELECT sn.{field}
        FROM snapshots sn
        JOIN scans s ON sn.scan_id = s.id
        WHERE sn.symbol = ?
        ORDER BY s.scanned_at DESC
        LIMIT ?
        """,
        (symbol, limit)
    ).fetchall()
    conn.close()
    # Fetch newest first, then reverse to the documented oldest→newest order.
    rows = rows[::-1]
    values = []
    for (v,) in rows:
        if v is not None:
            try:
                values.append(float(v))
            except (TypeError, ValueError):
                pass
    return values


def get_oi_zscore(symbol: str, current_oi: float, lookback: int = 20) -> float:
    """Z-score of current OI vs recent history. >1.5 = significant inflow."""
    series = get_symbol_series(symbol, "open_interest_usd", lookback)
    if len(series) < 5 or current_oi <= 0:
        return 0.0
    import statistics
    mu = statistics.mean(series)
    sigma = statistics.stdev(series) if len(series) > 1 else 0.0
    if sigma <= 0:
        return 0.0
    return (current_oi - mu) / sigma


def get_lsr_deviation(symbol: str, current_lsr: float, lookback: int = 20) -> float:
    """Z-score of current LSR vs recent history. < -1 = crowd shorting, > 1 = crowd longing."""
    series = get_symbol_series(symbol, "ls_ratio", lookback)
    if len(series) < 5 or current_lsr <= 0:
        return 0.0
    import statistics
    med = statistics.median(series)
    sigma = statistics.stdev(series) if len(series) > 1 else 0.0
    if sigma <= 0:
        return 0.0
    return (current_lsr - med) / sigma


def get_stats():
    """Return summary stats for the dashboard."""
    conn = sqlite3.connect(str(DB_PATH))
    scan_count = conn.execute("SELECT COUNT(*) FROM scans").fetchone()[0]
    first_scan = conn.execute("SELECT MIN(scanned_at) FROM scans").fetchone()[0]
    last_scan = conn.execute("SELECT MAX(scanned_at) FROM scans").fetchone()[0]
    conn.close()
    return {
        "total_scans": scan_count,
        "first_scan": first_scan,
        "last_scan": last_scan,
    }


# ── CLI ────────────────────────────────────────────────────
if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Usage: python history.py [save|latest|symbol SYM|extreme|cleanup|stats]")
        print("  save     — save latest scan_result.json to DB")
        print("  latest   — show latest scan from DB")
        print("  symbol X — show history for symbol X")
        print("  extreme  — show extreme events")
        print("  cleanup  — remove data older than 30 days")
        print("  stats    — show DB summary")
        sys.exit(0)

    cmd = sys.argv[1]

    if cmd == "save":
        data_file = WORKDIR / "scan_result.json"
        if data_file.exists():
            data = json.loads(data_file.read_text())
            if isinstance(data, dict) and "data" in data:
                data = data["data"]
            sid = save_scan(data)
            print(f"Saved scan #{sid} with {len(data)} pairs")
        else:
            print("scan_result.json not found — run scan first")

    elif cmd == "latest":
        rows = get_latest_snapshot()
        for r in rows[:20]:
            print(f"{r['symbol']:>12s}  score={r['score']:5.1f}  "
                  f"fund={(r['funding_rate_pct'] or 0):+.4f}%  "
                  f"OI/MC={(r['oi_mc_ratio'] or 0)*100:.1f}%")

    elif cmd == "symbol":
        sym = sys.argv[2] if len(sys.argv) > 2 else "BTCUSDT"
        rows = get_symbol_history(sym, 20)
        for r in reversed(rows):
            print(f"{r['scanned_at'][:19]}  "
                  f"fund={(r['funding_rate_pct'] or 0):+.4f}%  "
                  f"score={r['score']:.0f}  "
                  f"oi_mc={(r['oi_mc_ratio'] or 0)*100:.1f}%")

    elif cmd == "extreme":
        rows = get_extreme_events()
        for r in rows:
            print(f"{r['scanned_at'][:19]}  {r['symbol']:>12s}  "
                  f"fund={(r['funding_rate'] or 0):+.4f}  "
                  f"OI/MC={(r['oi_mc_ratio'] or 0)*100:.1f}%  "
                  f"score={r['score']:.0f}")

    elif cmd == "cleanup":
        cleanup_old_data()
        print("Cleaned up data older than 30 days")

    elif cmd == "stats":
        s = get_stats()
        print(f"Scans: {s['total_scans']}")
        print(f"First: {s['first_scan']}")
        print(f"Last:  {s['last_scan']}")
