"""Fetch and store Binance futures klines in a local SQLite store."""
from __future__ import annotations

import sqlite3
import time

import requests

from .bars import Bar, bars_from_rows
from .config import DAYTRADE_DB

KLINE_URL = "https://fapi.binance.com/fapi/v1/klines"

SCHEMA = """
CREATE TABLE IF NOT EXISTS klines (
    symbol TEXT NOT NULL,
    interval TEXT NOT NULL,
    ts INTEGER NOT NULL,
    open REAL,
    high REAL,
    low REAL,
    close REAL,
    volume REAL,
    PRIMARY KEY (symbol, interval, ts)
);
"""


def init_db(path=DAYTRADE_DB) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


def fetch(
    symbol: str,
    interval: str = "5m",
    start_ms: int | None = None,
    end_ms: int | None = None,
    limit: int = 1000,
) -> list[list]:
    """Fetch kline rows from Binance. Each row is the raw list form."""
    params = {"symbol": symbol, "interval": interval, "limit": limit}
    if start_ms is not None:
        params["startTime"] = start_ms
    if end_ms is not None:
        params["endTime"] = end_ms

    resp = requests.get(KLINE_URL, params=params, timeout=15)
    resp.raise_for_status()
    return resp.json()


def store(conn: sqlite3.Connection, symbol: str, interval: str, bars: list[Bar]) -> int:
    rows = [(b.ts, b.open, b.high, b.low, b.close, b.volume) for b in bars]
    conn.executemany(
        """
        INSERT OR REPLACE INTO klines
        (symbol, interval, ts, open, high, low, close, volume)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [(symbol, interval, ts, o, h, low, c, v) for ts, o, h, low, c, v in rows],
    )
    conn.commit()
    return len(rows)


def load(
    conn: sqlite3.Connection,
    symbol: str,
    interval: str = "5m",
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> list[Bar]:
    query = "SELECT ts, open, high, low, close, volume FROM klines WHERE symbol = ? AND interval = ?"
    params: list = [symbol, interval]
    if start_ms is not None:
        query += " AND ts >= ?"
        params.append(start_ms)
    if end_ms is not None:
        query += " AND ts <= ?"
        params.append(end_ms)
    query += " ORDER BY ts ASC"
    cur = conn.execute(query, params)
    return bars_from_rows(cur.fetchall())


def ensure(
    conn: sqlite3.Connection,
    symbols: list[str],
    interval: str = "5m",
    start_ms: int | None = None,
    end_ms: int | None = None,
    sleep: float = 0.2,
) -> dict[str, int]:
    """Fetch and persist klines for the given symbols. Returns counts."""
    counts: dict[str, int] = {}
    for symbol in symbols:
        rows = fetch(symbol, interval, start_ms, end_ms)
        bars = bars_from_rows(rows)
        counts[symbol] = store(conn, symbol, interval, bars)
        time.sleep(sleep)
    return counts
