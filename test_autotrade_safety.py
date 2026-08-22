from datetime import datetime, timezone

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


def test_analyze_opportunity_rejects_low_volatility(monkeypatch):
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

    assert opp is None
    assert skips and "volatility too low" in skips[0]


def test_analyze_opportunity_rejects_neutral_positive_funding(monkeypatch):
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

    assert opp is None
    assert skips and "neutral state with positive funding" in skips[0]


def test_analyze_opportunity_rejects_positive_funding_near_settlement(monkeypatch):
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

    assert opp is None
    assert skips and "near settlement with positive funding" in skips[0]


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
