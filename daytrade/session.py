"""Intraday session boundaries anchored to funding settlement times."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .config import SessionConfig


def to_dt(ts_ms: int) -> datetime:
    return datetime.fromtimestamp(ts_ms / 1000, timezone.utc)


def to_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def next_settlement(now: datetime, hours: tuple[int, ...] = (0, 8, 16)) -> datetime:
    candidates = []
    for hour in sorted(set(hours)):
        cand = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if cand <= now:
            cand += timedelta(days=1)
        candidates.append(cand)
    return min(candidates)


def previous_settlement(now: datetime, hours: tuple[int, ...] = (0, 8, 16)) -> datetime:
    candidates = []
    for hour in sorted(set(hours)):
        cand = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if cand > now:
            cand -= timedelta(days=1)
        candidates.append(cand)
    return max(candidates)


@dataclass(frozen=True)
class Session:
    start: datetime
    end: datetime
    orb_end: datetime
    deadline: datetime


def session_for(now: datetime, cfg: SessionConfig) -> Session:
    start = previous_settlement(now, cfg.settlement_hours_utc)
    end = next_settlement(now, cfg.settlement_hours_utc)
    orb_end = start + timedelta(minutes=cfg.or_minutes)
    deadline = end - timedelta(minutes=cfg.exit_lead_minutes)
    return Session(start=start, end=end, orb_end=orb_end, deadline=deadline)
