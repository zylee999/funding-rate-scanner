#!/usr/bin/env python3
"""Tests for binance_announcements.py (no network access required)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from binance_announcements import (
    parse_announcement,
    build_announcement_map,
    apply_announcements,
    _body_to_text,
    _extract_symbols,
    _to_base,
)


def test_parse_storj_settlement_mock():
    """The target scenario: STORJUSDT perpetual contract settled/removed."""
    title = "Binance Futures Will Delist STORJUSDT USDⓈ-M Perpetual Contract"
    body = ("STORJUSDT perpetual contract will be settled and removed "
            "on 2026-08-26 09:00 UTC.")
    ann = parse_announcement(title, body, release_date_ms=0, catalog="delisting")

    assert ann["impact"] == "bearish"
    assert ann["critical"] is True
    assert ann["trade_allowed"] is False
    assert "STORJ" in ann["symbols"]
    assert ann["event_time"] == "2026-08-26 09:00 UTC"


def test_parse_rich_text_body():
    """Body JSON rich text is flattened to plain text before classification."""
    body = json_body_with_text("This contract will be settled on 2026-08-26 09:00 UTC")
    ann = parse_announcement(
        "Binance Futures Will Delist STORJUSDT USDⓈ-M Perpetual Contract",
        body, catalog="delisting")
    assert ann["critical"] is True
    assert ann["trade_allowed"] is False
    assert ann["event_time"] == "2026-08-26 09:00 UTC"


def json_body_with_text(text):
    import json
    return json.dumps({
        "node": "root",
        "child": [{
            "node": "element", "tag": "p",
            "child": [{"node": "text", "text": text}],
        }],
    })


def test_symbol_extraction_quoted_and_bare():
    assert "STORJ" in _extract_symbols("Delist STORJUSDT USDⓈ-M Perpetual Contract")
    # Bare spot-style symbols from a "Delist X, Y, Z" title.
    syms = _extract_symbols("Binance Will Delist ICX, SCRT, STORJ on 2026-09-03")
    assert {"ICX", "SCRT", "STORJ"}.issubset(set(syms))


def test_to_base():
    assert _to_base("STORJUSDT") == "STORJ"
    assert _to_base("1000PEPEUSDT") == "1000PEPE"
    assert _to_base("STORJ") == "STORJ"


def test_map_and_apply_blocks_only_affected_symbol():
    ann = parse_announcement(
        "Binance Futures Will Delist STORJUSDT USDⓈ-M Perpetual Contract",
        "STORJUSDT perpetual contract will be settled and removed on 2026-08-26 09:00 UTC",
        catalog="delisting",
    )
    ann_map = build_announcement_map([ann])

    rows = [{"symbol": "STORJUSDT"}, {"symbol": "BTCUSDT"}]
    apply_announcements(rows, ann_map)

    storj = rows[0]
    assert storj["announcement_impact"] == "bearish"
    assert storj["announcement_critical"] is True
    assert storj["trade_allowed"] is False
    assert len(storj["announcements"]) == 1
    assert "Binance announcement" in (storj["announcement_reason"] or "")

    btc = rows[1]
    assert btc["announcements"] == []
    assert btc["trade_allowed"] is True
    assert btc["announcement_critical"] is False


def test_no_announcement_defaults_to_allowed():
    rows = [{"symbol": "ETHUSDT"}]
    apply_announcements(rows, {})
    assert rows[0]["trade_allowed"] is True
    assert rows[0]["announcements"] == []
    assert rows[0]["announcement_impact"] is None
    assert rows[0]["announcement_critical"] is False
    assert rows[0]["announcement_reason"] is None


def test_spot_only_removal_not_critical():
    """Spot/margin-only removal notices must not block futures symbols."""
    ann = parse_announcement(
        "Notice of Removal of Spot Trading Pairs - 2026-08-21", "", catalog="delisting")
    assert ann["impact"] == "neutral"
    assert ann["critical"] is False
    assert ann["trade_allowed"] is True


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
