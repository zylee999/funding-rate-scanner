from datetime import datetime, timezone

from daytrade.config import SessionConfig
from daytrade.session import (
    Session,
    next_settlement,
    previous_settlement,
    session_for,
    to_dt,
    to_ms,
)


def test_to_dt_to_ms_roundtrip():
    dt = datetime(2026, 8, 14, 12, 0, tzinfo=timezone.utc)
    assert to_dt(to_ms(dt)) == dt


def test_session_for_midday():
    cfg = SessionConfig()
    now = datetime(2026, 8, 14, 12, 0, tzinfo=timezone.utc)
    sess = session_for(now, cfg)
    assert sess.start.hour == 8
    assert sess.end.hour == 16
    assert sess.orb_end.hour == 8 and sess.orb_end.minute == 30
    assert sess.deadline.hour == 15 and sess.deadline.minute == 45


def test_settlement_exact_boundary():
    now = datetime(2026, 8, 14, 8, 0, tzinfo=timezone.utc)
    assert previous_settlement(now).hour == 8
    assert next_settlement(now).hour == 16
