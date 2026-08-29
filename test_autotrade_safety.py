import time
from datetime import datetime, timezone

import pytest

from trading_bot import autotrade


def test_position_params_is_risk_based():
    notional, margin, leverage = autotrade.position_params(
        balance=1000.0,
        signal="STRONG",
        risk_pct=0.01,
        stop_loss_pct=0.05,
    )

    assert notional == 200.0
    assert margin == 20.0
    assert leverage == 10


def test_position_params_clamps_leverage_to_stop_distance():
    notional, margin, leverage = autotrade.position_params(
        balance=1000.0,
        signal="STRONG",
        risk_pct=0.01,
        stop_loss_pct=0.15,
    )

    assert leverage == 6
    assert abs(notional - 66.67) < 0.01
    assert abs(margin - (notional / leverage)) < 0.01


def test_analyze_opportunity_strong_tier_uses_decimal_oi_mc(monkeypatch):
    monkeypatch.setattr(
        autotrade,
        "fetch_technicals",
        lambda symbol: {
            "ema50": 95.0,
            "last_close": 100.0,
            "atr14": 4.0,
            "atr_pct": 0.04,
            "adx14": 30.0,
            "price_above_ema50": True,
            "adx_ok": True,
        },
    )
    coin = {
        "symbol": "TESTUSDT",
        "score": 60,
        "funding_rate": -0.004,
        "price_change_pct": 1.0,
        "market_cap": 10_000_000.0,
        "volume_24h": 200_000_000.0,
        "oi_mc_ratio": 0.15,
        "ls_ratio": 1.0,
        "oi_delta": None,
        "market_state": "A",
    }

    opp, skips = autotrade.analyze_opportunity(coin, [], [], 1000.0, 0.01)

    assert opp is not None
    assert opp["signal"] == "STRONG"


def test_analyze_opportunity_weak_safe_is_executable(monkeypatch):
    monkeypatch.setattr(
        autotrade,
        "fetch_technicals",
        lambda symbol: {
            "ema50": 95.0,
            "last_close": 100.0,
            "atr14": 4.0,
            "atr_pct": 0.04,
            "adx14": 30.0,
            "price_above_ema50": True,
            "adx_ok": True,
        },
    )
    coin = {
        "symbol": "SAFEUSDT",
        "score": 52,
        "funding_rate": 0.001,
        "price_change_pct": 1.0,
        "market_cap": 10_000_000.0,
        "volume_24h": 20_000_000.0,
        "oi_mc_ratio": 0.03,
        "ls_ratio": 2.0,
        "oi_delta": None,
        "market_state": "A",
    }

    opp, skips = autotrade.analyze_opportunity(coin, [], [], 1000.0, 0.01)

    assert opp is not None
    assert opp["signal"] == "WEAK"
    assert opp["tier"] == "WEAK-safe"


def test_analyze_opportunity_rejects_invalid_market_data():
    coin = {
        "symbol": "BADUSDT",
        "data_invalid": True,
        "data_invalid_reason": "market cap inconsistent with 24h volume",
    }

    opp, skips = autotrade.analyze_opportunity(coin, [], [], 1000.0, 0.01)

    assert opp is None
    assert skips and "data invalid" in skips[0]


def test_analyze_opportunity_bluechip_uses_lower_floor(monkeypatch):
    monkeypatch.setattr(
        autotrade,
        "fetch_technicals",
        lambda symbol: {
            "ema50": 100.0,
            "last_close": 101.0,
            "atr14": 4.0,
            "atr_pct": 0.04,
            "adx14": 28.0,
            "er": 0.6,
            "price_above_ema50": True,
            "adx_ok": True,
        },
    )
    coin = {
        "symbol": "BLUEUSDT",
        "score": 36,
        "funding_rate": 0.001,
        "price_change_pct": 1.0,
        "market_cap": 10_000_000.0,
        "volume_24h": 200_000_000.0,
        "oi_mc_ratio": 0.03,
        "ls_ratio": 2.0,
        "oi_delta": None,
        "market_state": "A",
    }

    opp, skips = autotrade.analyze_opportunity(coin, [], [], 1000.0, 0.01)

    assert opp is not None
    assert opp["tier"] == "WEAK-bluechip"


def test_analyze_opportunity_accepts_low_volatility(monkeypatch):
    monkeypatch.setattr(
        autotrade,
        "fetch_technicals",
        lambda symbol: {
            "ema50": 100.0,
            "last_close": 101.0,
            "atr14": 2.0,
            "atr_pct": 0.02,
            "adx14": 28.0,
            "er": 0.6,
            "price_above_ema50": True,
            "adx_ok": True,
        },
    )
    coin = {
        "symbol": "LOWVOLUSDT",
        "score": 60,
        "funding_rate": -0.004,
        "price_change_pct": 1.0,
        "market_cap": 10_000_000.0,
        "volume_24h": 20_000_000.0,
        "oi_mc_ratio": 0.1,
        "ls_ratio": 1.0,
        "oi_delta": None,
        "market_state": "A",
    }

    opp, skips = autotrade.analyze_opportunity(coin, [], [], 1000.0, 0.01)

    assert opp is not None
    assert not skips


def test_analyze_opportunity_accepts_neutral_positive_funding(monkeypatch):
    monkeypatch.setattr(
        autotrade,
        "fetch_technicals",
        lambda symbol: {
            "ema50": 100.0,
            "last_close": 101.0,
            "atr14": 4.0,
            "atr_pct": 0.04,
            "adx14": 28.0,
            "er": 0.6,
            "price_above_ema50": True,
            "adx_ok": True,
        },
    )
    coin = {
        "symbol": "NEUTRALUSDT",
        "score": 60,
        "funding_rate": 0.001,
        "price_change_pct": 1.0,
        "market_cap": 10_000_000.0,
        "volume_24h": 20_000_000.0,
        "oi_mc_ratio": 0.1,
        "ls_ratio": 1.0,
        "oi_delta": None,
        "market_state": "N",
        "countdown_sec": 3600,
    }

    opp, skips = autotrade.analyze_opportunity(coin, [], [], 1000.0, 0.01)

    assert opp is not None
    assert not skips


def test_analyze_opportunity_accepts_positive_funding_near_settlement(monkeypatch):
    monkeypatch.setattr(
        autotrade,
        "fetch_technicals",
        lambda symbol: {
            "ema50": 100.0,
            "last_close": 101.0,
            "atr14": 4.0,
            "atr_pct": 0.04,
            "adx14": 28.0,
            "er": 0.6,
            "price_above_ema50": True,
            "adx_ok": True,
        },
    )
    coin = {
        "symbol": "SETTLEUSDT",
        "score": 60,
        "funding_rate": 0.001,
        "price_change_pct": 1.0,
        "market_cap": 10_000_000.0,
        "volume_24h": 20_000_000.0,
        "oi_mc_ratio": 0.1,
        "ls_ratio": 1.0,
        "oi_delta": None,
        "market_state": "A",
        "countdown_sec": 1000,
    }

    opp, skips = autotrade.analyze_opportunity(coin, [], [], 1000.0, 0.01)

    assert opp is not None
    assert not skips


def test_analyze_opportunity_trend_mode_bypasses_funding_score(monkeypatch):
    monkeypatch.setattr(
        autotrade,
        "fetch_technicals",
        lambda symbol: {
            "ema50": 100.0,
            "last_close": 101.5,
            "atr14": 4.0,
            "atr_pct": 0.04,
            "adx14": 28.0,
            "er": 0.6,
            "price_above_ema50": True,
            "adx_ok": True,
        },
    )
    coin = {
        "symbol": "TRENDUSDT",
        "score": 20,
        "funding_rate": 0.001,
        "price_change_pct": 1.0,
        "market_cap": 1_000_000.0,
        "volume_24h": 2_000_000.0,
        "oi_mc_ratio": 0.1,
        "ls_ratio": 2.0,
        "oi_delta": None,
    }

    opp, skips = autotrade.analyze_opportunity(
        coin, [], [], 1000.0, 0.01, trend_mode=True
    )

    assert opp is not None
    assert opp["mode"] == "trend"
    assert opp["signal"] == "TREND"
    assert opp["use_trailing"] is True
    assert opp["trailing_percent"] == 0.06


def test_analyze_opportunity_trend_mode_rejects_extended_entry(monkeypatch):
    monkeypatch.setattr(
        autotrade,
        "fetch_technicals",
        lambda symbol: {
            "ema50": 100.0,
            "last_close": 105.0,
            "atr14": 4.0,
            "atr_pct": 0.04,
            "adx14": 28.0,
            "er": 0.6,
            "price_above_ema50": True,
            "adx_ok": True,
        },
    )
    coin = {
        "symbol": "EXTENDEDUSDT",
        "score": 60,
        "funding_rate": 0.001,
        "price_change_pct": 1.0,
        "market_cap": 1_000_000.0,
        "volume_24h": 2_000_000.0,
        "oi_mc_ratio": 0.1,
        "ls_ratio": 2.0,
        "oi_delta": None,
    }

    opp, skips = autotrade.analyze_opportunity(
        coin, [], [], 1000.0, 0.01, trend_mode=True
    )

    assert opp is None
    assert skips and "extended above EMA50" in skips[0]


def test_recalculate_daily_loss_only_counts_realized_pnl(monkeypatch):
    class FakeExchange:
        def fetch_income_history(self, code, limit=200):
            now = datetime.now(timezone.utc).timestamp() * 1000
            return [
                {"timestamp": now, "type": "REALIZED_PNL", "income": -2.0},
                {"timestamp": now, "type": "FUNDING_FEE", "income": -5.0},
                {"timestamp": now, "type": "COMMISSION", "income": -1.0},
            ]

    monkeypatch.setattr(autotrade, "get_exchange", lambda: FakeExchange())
    state = {"daily_loss": 0.0}

    autotrade.recalculate_daily_loss(state)

    assert state["daily_loss"] == 2.0


def test_open_position_uses_partial_fill_quantity(monkeypatch):
    class FakeExchange:
        def __init__(self):
            self.orders = []

        def set_leverage(self, *args, **kwargs):
            return None

        def fetch_ticker(self, sym):
            return {"last": 100.0, "close": 100.0}

        def price_to_precision(self, sym, price):
            return round(price, 8)

        def amount_to_precision(self, sym, qty):
            return 1.0

        def create_order(self, sym, kind, side, qty, price=None, params=None):
            self.orders.append(kind)
            if kind == "limit":
                return {
                    "id": "LIMIT1",
                    "status": "closed",
                    "filled": 0.5,
                    "average": 99.9,
                    "cost": 49.95,
                }
            return {"id": kind, "status": "closed"}

        def fetch_order(self, order_id, sym):
            return {
                "id": order_id,
                "status": "closed",
                "filled": 0.5,
                "average": 99.9,
                "cost": 49.95,
            }

        def fetch_positions(self, sym=None):
            return [{"contracts": 0.5}]

    exchange = FakeExchange()
    monkeypatch.setattr(autotrade, "get_exchange", lambda: exchange)

    result = autotrade.open_position(
        "TESTUSDT",
        notional_usd=100.0,
        leverage=10,
        stop_loss_pct=0.08,
        take_profit_pct=0.16,
    )

    assert result["quantity"] == 0.5
    assert "market" not in exchange.orders


# ── P0-2: stale scan data must block entry ────────────────────────────────────


def test_analyze_opportunity_rejects_stale_scan_data(monkeypatch):
    monkeypatch.setattr(
        autotrade,
        "fetch_technicals",
        lambda symbol: {
            "ema50": 95.0,
            "last_close": 100.0,
            "atr14": 4.0,
            "atr_pct": 0.04,
            "adx14": 30.0,
            "price_above_ema50": True,
            "adx_ok": True,
        },
    )
    coin = {
        "symbol": "STALEUSDT",
        "score": 60,
        "funding_rate": -0.004,
        "price_change_pct": 1.0,
        "market_cap": 10_000_000.0,
        "volume_24h": 200_000_000.0,
        "oi_mc_ratio": 0.15,
        "ls_ratio": 1.0,
        "oi_delta": None,
        "market_state": "A",
        "scanned_at": time.time() - 3600,  # 1 hour old
    }

    opp, skips = autotrade.analyze_opportunity(coin, [], [], 1000.0, 0.01)

    assert opp is None
    assert skips and "stale scan data" in skips[0]


def test_analyze_opportunity_accepts_fresh_scan_data(monkeypatch):
    monkeypatch.setattr(
        autotrade,
        "fetch_technicals",
        lambda symbol: {
            "ema50": 95.0,
            "last_close": 100.0,
            "atr14": 4.0,
            "atr_pct": 0.04,
            "adx14": 30.0,
            "price_above_ema50": True,
            "adx_ok": True,
        },
    )
    coin = {
        "symbol": "FRESHUSDT",
        "score": 60,
        "funding_rate": -0.004,
        "price_change_pct": 1.0,
        "market_cap": 10_000_000.0,
        "volume_24h": 200_000_000.0,
        "oi_mc_ratio": 0.15,
        "ls_ratio": 1.0,
        "oi_delta": None,
        "market_state": "A",
        "scanned_at": time.time(),
    }

    opp, skips = autotrade.analyze_opportunity(coin, [], [], 1000.0, 0.01)

    assert opp is not None
    assert not skips


def test_stale_scan_data_rejected_in_trend_mode_too(monkeypatch):
    # The freshness gate sits before signal grading, so it also blocks the
    # trend-mode entry path (which otherwise bypasses the funding score gate).
    monkeypatch.setattr(
        autotrade,
        "fetch_technicals",
        lambda symbol: {
            "ema50": 100.0,
            "last_close": 101.5,
            "atr14": 4.0,
            "atr_pct": 0.04,
            "adx14": 28.0,
            "er": 0.6,
            "price_above_ema50": True,
            "adx_ok": True,
        },
    )
    coin = {
        "symbol": "STALETRENDUSDT",
        "score": 20,
        "funding_rate": 0.001,
        "price_change_pct": 1.0,
        "market_cap": 1_000_000.0,
        "volume_24h": 2_000_000.0,
        "oi_mc_ratio": 0.1,
        "ls_ratio": 2.0,
        "oi_delta": None,
        "scanned_at": time.time() - 7200,  # 2 hours old
    }

    opp, skips = autotrade.analyze_opportunity(
        coin, [], [], 1000.0, 0.01, trend_mode=True
    )

    assert opp is None
    assert skips and "stale scan data" in skips[0]


def test_scan_freshness_reason_respects_configured_threshold(monkeypatch):
    monkeypatch.setattr(autotrade, "SCAN_MAX_AGE_MIN", 5)
    now = 1_000_000.0

    assert (
        autotrade.scan_freshness_reason({"scanned_at": now - 100}, now=now)
        is None
    )
    assert "stale" in autotrade.scan_freshness_reason(
        {"scanned_at": now - 1000}, now=now
    )
    # Missing timestamp (legacy row) cannot be proven stale, so it is allowed.
    assert autotrade.scan_freshness_reason({}, now=now) is None


# ── P0-3: protection order coverage must be >= position ────────────────────────


def test_protection_covered_qty_exact_equal():
    # SL covers exactly the position; TP failed (None).
    covered = autotrade._protection_covered_qty(
        [{"amount": 0.5}, None], fallback_qty=0.5
    )
    assert covered == 0.5


def test_protection_covered_qty_less_than_position():
    covered = autotrade._protection_covered_qty(
        [{"amount": 0.3}], fallback_qty=0.5
    )
    assert covered < 0.5


def test_protection_covered_qty_sums_multiple_orders():
    covered = autotrade._protection_covered_qty(
        [{"amount": 0.3}, {"amount": 0.2}], fallback_qty=0.5
    )
    assert covered == 0.5


def test_open_position_failsafe_closes_when_protection_under_covers(monkeypatch):
    class FakeExchange:
        def __init__(self):
            self.orders = []

        def set_leverage(self, *a, **k):
            return None

        def fetch_ticker(self, sym):
            return {"last": 100.0, "close": 100.0}

        def price_to_precision(self, sym, p):
            return round(p, 8)

        def amount_to_precision(self, sym, q):
            return 1.0

        def create_order(self, sym, kind, side, qty, price=None, params=None):
            self.orders.append((kind, params))
            if kind == "limit":
                return {
                    "id": "L1",
                    "status": "closed",
                    "filled": 1.0,
                    "average": 100.0,
                    "cost": 100.0,
                }
            if kind == "stop_market":
                # Under-covered SL: only 0.3 of the 1.0 position.
                return {"id": "SL1", "status": "closed", "amount": 0.3}
            if kind == "take_profit_market":
                raise Exception("TP placement failed")
            return {"id": kind, "status": "closed", "amount": qty}

        def fetch_order(self, oid, sym):
            return {
                "id": oid,
                "status": "closed",
                "filled": 1.0,
                "average": 100.0,
                "cost": 100.0,
            }

        def fetch_positions(self, sym=None):
            return [{"contracts": 1.0}]

    exchange = FakeExchange()
    monkeypatch.setattr(autotrade, "get_exchange", lambda: exchange)

    with pytest.raises(RuntimeError) as excinfo:
        autotrade.open_position("TESTUSDT", 100.0, 10, 0.08, 0.16)

    assert "protection coverage" in str(excinfo.value)
    # Fail-safe: a reduceOnly market sell was emitted to close the entry.
    market_sells = [p for k, p in exchange.orders if k == "market"]
    assert market_sells, "fail-safe market close not emitted"
    assert market_sells[-1] == {"reduceOnly": True}


# ── P0-4: entry retry after timeout must not double-order ──────────────────────


def test_open_position_idempotent_on_entry_timeout(monkeypatch):
    class TimeoutExchange:
        def __init__(self):
            self.sent_orders = []  # orders that actually reached the exchange
            self.buy_market_orders = 0
            self.client_id = None

        def set_leverage(self, *a, **k):
            return None

        def fetch_ticker(self, sym):
            return {"last": 100.0, "close": 100.0}

        def price_to_precision(self, sym, p):
            return round(p, 8)

        def amount_to_precision(self, sym, q):
            return 1.0

        def create_order(self, sym, kind, side, qty, price=None, params=None):
            if kind == "limit":
                # Simulate: the order reaches the exchange and fills, but the
                # client times out before it sees the response.
                self.client_id = (params or {}).get("newClientOrderId")
                order = {
                    "id": "ENTRY1",
                    "status": "closed",
                    "filled": 1.0,
                    "average": 100.0,
                    "cost": 100.0,
                    "info": {"clientOrderId": self.client_id},
                }
                self.sent_orders.append(order)
                raise Exception("network timeout after submit")
            if kind == "market" and side == "buy":
                self.buy_market_orders += 1
            return {"id": kind, "status": "closed", "amount": qty}

        def fetch_open_orders(self, sym):
            return []

        def fetch_closed_orders(self, sym):
            return self.sent_orders

        def fetch_positions(self, sym=None):
            return [{"contracts": 1.0}]

    exchange = TimeoutExchange()
    monkeypatch.setattr(autotrade, "get_exchange", lambda: exchange)

    result = autotrade.open_position("TESTUSDT", 100.0, 10, 0.08, 0.16)

    assert result["quantity"] == 1.0
    assert exchange.buy_market_orders == 0
    assert len(exchange.sent_orders) == 1  # only the original entry reached the exchange
