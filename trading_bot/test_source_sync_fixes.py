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


def test_open_position_uses_filled_quantity(monkeypatch):
    class FillExchange:
        def set_leverage(self, *args, **kwargs):
            return None

        def fetch_ticker(self, sym):
            return {"last": 100.0}

        def amount_to_precision(self, sym, qty):
            return round(qty, 6)

        def price_to_precision(self, sym, price):
            return round(price, 6)

        def create_order(self, sym, kind, side, qty, price=None, params=None):
            if kind == "limit":
                return {"id": "LIMIT1", "status": "new"}
            return {"id": "MARKET1", "filled": qty, "amount": qty,
                    "average": 101.0, "cost": qty * 101.0}

        def fetch_order(self, order_id, sym):
            return {"id": order_id, "status": "closed", "filled": 0.5,
                    "average": 99.9, "cost": 49.95}

        def cancel_order(self, order_id, sym):
            return None

        def fetch_positions(self, sym=None):
            return []

        def market(self, sym):
            return {"id": sym.replace("/USDT:USDT", "").replace("USDT", "") + "USDT"}

    ex = FillExchange()
    monkeypatch.setattr(autotrade, "get_exchange", lambda: ex)
    monkeypatch.setattr(autotrade, "place_algo_order",
                        lambda *a, **k: {"algoId": "A1"})
    result = autotrade.open_position(
        "TEST/USDT:USDT", "buy", nominal_usd=100.0,
        stop_loss_pct=0.08, leverage=10, take_profit_pct=0.16,
    )
    assert result["quantity"] == 0.5
    assert result["entry_price"] == 99.9


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
