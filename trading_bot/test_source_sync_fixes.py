#!/usr/bin/env python3
"""Tests for source fixes ported into the runtime autotrade copy."""
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import autotrade


class FakeExchange:
    def __init__(self):
        self.balance = {"USDT": {"free": 100.0, "total": 120.0}}
        self.incomes = [
            {
                "timestamp": datetime.now(timezone.utc).timestamp() * 1000,
                "type": "REALIZED_PNL",
                "income": -2.0,
            },
            {
                "timestamp": datetime.now(timezone.utc).timestamp() * 1000,
                "type": "FUNDING_FEE",
                "income": -5.0,
            },
        ]

    def fetch_balance(self):
        return self.balance

    def fetch_income_history(self, code, limit=200):
        return self.incomes


def test_get_account_equity_includes_unrealized(monkeypatch):
    ex = FakeExchange()
    monkeypatch.setattr(autotrade, "get_exchange", lambda: ex)
    monkeypatch.setattr(
        autotrade,
        "get_active_positions",
        lambda: [{"unrealizedPnl": 3.5}],
    )
    assert autotrade.get_account_equity() == 123.5


def test_recalculate_daily_loss_only_counts_realized(monkeypatch):
    ex = FakeExchange()
    monkeypatch.setattr(autotrade, "get_exchange", lambda: ex)
    monkeypatch.setattr(autotrade, "retry_call", lambda fn, *a, **k: fn(*a, **k))
    state = {"daily_loss": 0.0}
    autotrade.recalculate_daily_loss(state)
    assert state["daily_loss"] == 2.0


def test_leverage_safety_constants_are_positive():
    assert autotrade.MAX_LEVERAGE >= 1
    assert 0 < autotrade.LIQUIDATION_SAFETY <= 1


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
