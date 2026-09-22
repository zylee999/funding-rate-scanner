#!/usr/bin/env python3
"""Minimal regression tests for the same-day closed-today cooldown.

Covers:
  A. after a close, closed_today contains the symbol (mark_closed_today + run())
  B. analyze_opportunity skips symbols in closed_today ("closed today already")
  C. reset_daily clears closed_today on day change
  D. one run closes a symbol and never reopens it (smoke test)
  plus reconcile.py backfilling closed_today for same-day TP/SL closes.

No live exchange calls, no real orders, no writes to the real state.json.
"""
import datetime as _dt
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import autotrade
import reconcile

TODAY = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")


class _FixedNow:
    """Fake autotrade.datetime with a fixed UTC clock (2026-08-31)."""

    @staticmethod
    def now(tz=None):
        return _dt.datetime(2026, 8, 31, 12, 0, 0, tzinfo=tz or _dt.timezone.utc)


class _FakeIncomeAPI:
    def __init__(self, rows):
        self._rows = rows

    def fapiPrivateGetIncome(self, params):
        return self._rows


def _fresh_state():
    return {
        "phase": 1,
        "model": "defensive",
        "daily_start_balance": 1000.0,
        "daily_loss": 0.0,
        "daily_trades": 0,
        "last_reset": TODAY,
        "stopped": False,
        "consecutive_losses": 0,
        "opened_today": {"date": TODAY, "symbols": []},
        "closed_today": {"date": TODAY, "symbols": []},
        "trade_log": [],
    }


def _open_rec(symbol, hours_ago=1.0):
    """A trade_log ``open`` record for ``symbol``.

    Required for a live position to count as **bot-owned**: since 2026-09-22 the
    exit loop only touches positions whose latest trade_log entry is an ``open``
    within ``BOT_OWNERSHIP_MAX_OPEN_AGE_DAYS`` (see
    ``autotrade._bot_owned_symbols``). A position without such a record is
    treated as user-operated and left alone.
    """
    return {
        "action": "open",
        "symbol": symbol,
        "asset_class": "加密",
        "time": (_dt.datetime.now(_dt.timezone.utc)
                 - _dt.timedelta(hours=hours_ago)).isoformat(),
    }


# ── A: closed_today records the symbol after a close ─────────────────────────

def test_mark_closed_today_records_symbol():
    state = _fresh_state()
    autotrade.mark_closed_today(state, "BTCUSDT")
    assert state["closed_today"]["date"] == TODAY
    assert state["closed_today"]["symbols"] == ["BTCUSDT"]


def test_mark_closed_today_dedupes():
    state = _fresh_state()
    autotrade.mark_closed_today(state, "BTCUSDT")
    autotrade.mark_closed_today(state, "BTCUSDT")
    assert state["closed_today"]["symbols"] == ["BTCUSDT"]


def test_mark_closed_today_switches_day_bucket():
    state = {"closed_today": {"date": "2026-01-01", "symbols": ["OLDUSDT"]}}
    autotrade.mark_closed_today(state, "NEWUSDT")
    assert state["closed_today"]["date"] == TODAY
    assert state["closed_today"]["symbols"] == ["NEWUSDT"]


# ── B: analyze_opportunity skips closed_today symbols ────────────────────────

def test_analyze_opportunity_skips_closed_today():
    opp, skips = autotrade.analyze_opportunity(
        {"symbol": "FOOUSDT"}, held=[], opened_today=[], balance=1000.0,
        closed_today=["FOOUSDT"],
    )
    assert opp is None
    assert skips == ["closed today already"]


def test_analyze_opportunity_closed_today_default_is_noop():
    opp, skips = autotrade.analyze_opportunity(
        {"symbol": "FOOUSDT"}, held=[], opened_today=[], balance=1000.0,
    )
    # No closed_today passed: guard must not fire (fails later at score gate).
    assert opp is None
    assert skips != ["closed today already"]
    assert "score" in skips[0]


# ── C: reset_daily clears closed_today on day change ─────────────────────────

def test_reset_daily_clears_closed_today_on_day_change(monkeypatch):
    monkeypatch.setattr(autotrade, "datetime", _FixedNow)
    state = {
        "last_reset": "2026-08-30",
        "daily_start_balance": 0,
        "daily_loss": 5.0,
        "daily_trades": 3,
        "stopped": True,
        "consecutive_losses": 2,
        "opened_today": {"date": "2026-08-30", "symbols": ["BTCUSDT"]},
        "closed_today": {"date": "2026-08-30", "symbols": ["BTCUSDT"]},
    }
    autotrade.reset_daily(state, 1000.0)
    assert state["closed_today"] == {"date": "2026-08-31", "symbols": []}
    assert state["opened_today"] == {"date": "2026-08-31", "symbols": []}


def test_reset_daily_keeps_closed_today_within_same_day(monkeypatch):
    monkeypatch.setattr(autotrade, "datetime", _FixedNow)
    state = {
        "last_reset": "2026-08-31",
        "daily_start_balance": 0,
        "daily_loss": 0.0,
        "daily_trades": 0,
        "stopped": False,
        "consecutive_losses": 0,
        "opened_today": {"date": "2026-08-31", "symbols": []},
        "closed_today": {"date": "2026-08-31", "symbols": ["BTCUSDT"]},
    }
    autotrade.reset_daily(state, 1000.0)
    assert state["closed_today"]["symbols"] == ["BTCUSDT"]


def test_reset_daily_heals_stale_closed_today_date(monkeypatch):
    monkeypatch.setattr(autotrade, "datetime", _FixedNow)
    state = {
        "last_reset": "2026-08-31",
        "daily_start_balance": 0,
        "daily_loss": 0.0,
        "daily_trades": 0,
        "stopped": False,
        "consecutive_losses": 0,
        "opened_today": {"date": "2026-08-31", "symbols": []},
        "closed_today": {"date": "2026-08-01", "symbols": ["BTCUSDT"]},
    }
    autotrade.reset_daily(state, 1000.0)
    assert state["closed_today"] == {"date": "2026-08-31", "symbols": []}


# ── D: one run closes and never reopens the same symbol ──────────────────────

def test_run_closes_and_does_not_reopen_same_symbol(monkeypatch, capsys):
    state = _fresh_state()
    # The position must be bot-owned for the exit loop to touch it
    # (2026-09-22 ownership filter) → seed a recent trade_log open record.
    state["trade_log"] = [_open_rec("BTCUSDT")]
    saved = {}
    calls = {"positions": 0, "closed": [], "opened": 0}

    def fake_positions():
        calls["positions"] += 1
        if calls["positions"] == 1:
            return [{
                "symbol": "BTC/USDT:USDT", "contracts": 1.0, "side": "long",
                "unrealizedPnl": 0.0, "_open_ts_ms": 123456,
            }]
        return []

    monkeypatch.setattr(autotrade, "load_state", lambda: state)
    monkeypatch.setattr(autotrade, "save_state", lambda s: saved.update(s))
    monkeypatch.setattr(autotrade, "get_account_equity", lambda: 1000.0)
    monkeypatch.setattr(autotrade, "recalculate_daily_loss", lambda s: None)
    monkeypatch.setattr(autotrade, "get_active_positions", fake_positions)
    monkeypatch.setattr(autotrade, "get_scanner_top", lambda n: [{"symbol": "BTCUSDT"}])
    monkeypatch.setattr(autotrade, "market_trend_enabled", lambda: False)
    # check_exit now takes (pos, coins, state) — the third arg carries state so
    # TradFi time-limit exits can read the open timestamp.
    monkeypatch.setattr(
        autotrade, "check_exit",
        lambda pos, coins, state=None: (True, "test close"),
    )
    monkeypatch.setattr(
        autotrade, "close_position",
        lambda symbol: calls["closed"].append(symbol) or 999,
    )
    monkeypatch.setattr(autotrade, "fetch_realized_pnl", lambda symbol, since_ms: 0.0)

    def _forbid_open(*a, **k):
        calls["opened"] += 1
        raise AssertionError("open_position called for a symbol closed today")

    monkeypatch.setattr(autotrade, "open_position", _forbid_open)

    autotrade.run()

    out, err = capsys.readouterr()
    assert calls["closed"] == ["BTCUSDT"]
    assert saved["closed_today"]["symbols"] == ["BTCUSDT"]
    assert calls["opened"] == 0
    assert "closed today already" in err


def test_run_leaves_manual_position_untouched(monkeypatch, capsys):
    """A live position with no recent trade_log open record is user-operated.

    2026-09-22 ownership filter: the exit loop must skip it entirely — before
    that change the bot market-closed any position it could see, including the
    user's hand-opened ones.
    """
    state = _fresh_state()          # trade_log empty → not bot-owned
    calls = {"positions": 0, "closed": []}

    def fake_positions():
        calls["positions"] += 1
        if calls["positions"] == 1:
            return [{
                "symbol": "ETH/USDT:USDT", "contracts": 2.0, "side": "long",
                "unrealizedPnl": -5.0, "_open_ts_ms": 123456,
            }]
        return []

    monkeypatch.setattr(autotrade, "load_state", lambda: state)
    monkeypatch.setattr(autotrade, "save_state", lambda s: None)
    monkeypatch.setattr(autotrade, "get_account_equity", lambda: 1000.0)
    monkeypatch.setattr(autotrade, "recalculate_daily_loss", lambda s: None)
    monkeypatch.setattr(autotrade, "get_active_positions", fake_positions)
    monkeypatch.setattr(autotrade, "get_scanner_top", lambda n: [{"symbol": "ETHUSDT"}])
    monkeypatch.setattr(autotrade, "market_trend_enabled", lambda: False)
    monkeypatch.setattr(
        autotrade, "check_exit",
        lambda pos, coins, state=None: (True, "must never be reached"),
    )
    monkeypatch.setattr(
        autotrade, "close_position",
        lambda symbol: calls["closed"].append(symbol) or 999,
    )

    def _forbid_open(*a, **k):
        raise AssertionError("open_position must not be called")

    monkeypatch.setattr(autotrade, "open_position", _forbid_open)

    autotrade.run()

    out, _err = capsys.readouterr()
    assert calls["closed"] == []
    assert "SKIP CLOSE ETHUSDT" in out


# ── reconcile.py: same-day TP/SL closes also fill closed_today ───────────────

def test_reconcile_backfills_closed_today_for_today_close(monkeypatch, tmp_path, capsys):
    close_ts = int(_dt.datetime.now(_dt.timezone.utc).timestamp() * 1000)
    state = _fresh_state()
    state["trade_log"] = [{
        "action": "open", "symbol": "BEATUSDT",
        "time": _dt.datetime.fromtimestamp(
            close_ts / 1000 - 1000, tz=_dt.timezone.utc
        ).isoformat(),
    }]
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps(state))
    monkeypatch.setattr(reconcile, "STATE_FILE", state_file)
    monkeypatch.setattr(
        autotrade, "get_exchange",
        lambda: _FakeIncomeAPI([{
            # Binance income API returns the FULL USDT-M symbol.
            "incomeType": "REALIZED_PNL", "symbol": "BEATUSDT",
            "time": close_ts, "income": "0.5",
        }]),
    )
    reconcile.main()
    capsys.readouterr()
    saved = json.loads(state_file.read_text())
    # base_symbol() yields the base coin ("BEAT"); sym + "USDT" must land in
    # closed_today as the full symbol "BEATUSDT", never "BEATUSDTUSDT".
    assert saved["closed_today"]["symbols"] == ["BEATUSDT"]
    assert saved["closed_today"]["date"] == TODAY
    assert "BEATUSDTUSDT" not in saved["closed_today"]["symbols"]


def test_reconcile_ignores_yesterday_close_for_closed_today(monkeypatch, tmp_path, capsys):
    close_ts = int(
        (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=30)).timestamp() * 1000
    )
    state = _fresh_state()
    state["trade_log"] = [{
        "action": "open", "symbol": "BTCUSDT",
        "time": _dt.datetime.fromtimestamp(
            close_ts / 1000 - 1000, tz=_dt.timezone.utc
        ).isoformat(),
    }]
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps(state))
    monkeypatch.setattr(reconcile, "STATE_FILE", state_file)
    monkeypatch.setattr(
        autotrade, "get_exchange",
        lambda: _FakeIncomeAPI([{
            "incomeType": "REALIZED_PNL", "symbol": "BTCUSDT",
            "time": close_ts, "income": "0.5",
        }]),
    )
    reconcile.main()
    capsys.readouterr()
    saved = json.loads(state_file.read_text())
    # Close is from a past UTC day: must not leak into today's cooldown.
    assert saved["closed_today"]["symbols"] == []


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
