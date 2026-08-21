"""Bar value object and conversion helpers."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Bar:
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


def bars_from_rows(rows: list) -> list[Bar]:
    """Convert Binance kline rows (lists or dicts) into Bar objects."""
    out: list[Bar] = []
    for row in rows:
        if isinstance(row, dict):
            out.append(
                Bar(
                    ts=int(row["ts"]),
                    open=float(row["open"]),
                    high=float(row["high"]),
                    low=float(row["low"]),
                    close=float(row["close"]),
                    volume=float(row.get("volume", 0) or 0),
                )
            )
        else:
            out.append(
                Bar(
                    ts=int(row[0]),
                    open=float(row[1]),
                    high=float(row[2]),
                    low=float(row[3]),
                    close=float(row[4]),
                    volume=float(row[5]) if len(row) > 5 else 0.0,
                )
            )
    return out
