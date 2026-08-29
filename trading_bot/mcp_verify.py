#!/usr/bin/env python3
"""
Precise entry verification via Binance MCP with Binance REST fallback.

The local scanner builds candidates from its cached universe.  This module
re-checks a finalist against live Binance data before autotrade places an
order.  MCP is the primary source; if the OAuth keychain entry is unavailable,
the public Binance Futures REST API is used as a same-source fallback.
"""

import json
import os
import subprocess
import sys
from typing import Optional

import requests

MCP_URL = "https://agent.binance.com/mcp/agentic"
KEYCHAIN_SERVICE = "Codex MCP Credentials"
KEYCHAIN_ACCOUNT = "binance-mcp-server|691e3e435ca03f0e"
BINANCE_FAPI = "https://fapi.binance.com"

PRICE_TOLERANCE = float(os.environ.get("MCP_PRICE_TOLERANCE", "0.05"))
FUNDING_TOLERANCE = float(os.environ.get("MCP_FUNDING_TOLERANCE", "0.0005"))
VOLUME_TOLERANCE = float(os.environ.get("MCP_VOLUME_TOLERANCE", "0.50"))
OI_TOLERANCE = float(os.environ.get("MCP_OI_TOLERANCE", "0.50"))
MIN_OI_USD = float(os.environ.get("MCP_MIN_OI_USD", "3000"))
CHG_TOLERANCE_PP = float(os.environ.get("MCP_CHG_TOLERANCE_PP", "5.0"))
MIN_DEPTH_USD = float(os.environ.get("MCP_MIN_DEPTH_USD", "3000"))
MAX_SPREAD_PCT = float(os.environ.get("MCP_MAX_SPREAD_PCT", "0.01"))
REQUEST_TIMEOUT = float(os.environ.get("MCP_REQUEST_TIMEOUT", "15"))

_session: Optional[requests.Session] = None
_token: Optional[str] = None


def _load_token() -> Optional[str]:
    """Return the Binance MCP OAuth access token stored by ``codex mcp add``."""
    global _token
    if _token:
        return _token
    try:
        raw = subprocess.check_output(
            [
                "security",
                "find-generic-password",
                "-s",
                KEYCHAIN_SERVICE,
                "-a",
                KEYCHAIN_ACCOUNT,
                "-w",
            ],
            text=True,
            timeout=REQUEST_TIMEOUT,
        ).strip()
        _token = json.loads(raw)["token_response"]["access_token"]
        return _token
    except Exception as e:
        sys.stderr.write(f"[mcp] keychain token unavailable: {e}\n")
        return None


def _mcp_post(method: str, params: dict, req_id: int) -> Optional[dict]:
    global _session
    if _session is None:
        token = _load_token()
        if not token:
            return None
        _session = requests.Session()
        _session.headers.update(
            {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {token}",
            }
        )
        try:
            init = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "autotrade-mcp-verify", "version": "1.0"},
                },
            }
            r = _session.post(MCP_URL, json=init, timeout=REQUEST_TIMEOUT)
            sid = r.headers.get("mcp-session-id")
            if sid:
                _session.headers["mcp-session-id"] = sid
            _session.post(
                MCP_URL,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                timeout=REQUEST_TIMEOUT,
            )
        except Exception as e:
            sys.stderr.write(f"[mcp] session init failed: {e}\n")
            _session = None
            return None
    try:
        r = _session.post(
            MCP_URL,
            json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
            timeout=REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        return r.json()
    except Exception as e:
        sys.stderr.write(f"[mcp] request failed ({method}): {e}\n")
        return None


def mcp_execute(tool_name: str, arguments: dict, req_id: int) -> Optional[dict]:
    """Execute a Binance MCP tool and return the first JSON text payload."""
    resp = _mcp_post(
        "tools/call",
        {
            "name": "tool_execute",
            "arguments": {"toolName": tool_name, "arguments": arguments},
        },
        req_id,
    )
    if not resp or "result" not in resp:
        return None
    result = resp["result"]
    if result.get("isError"):
        return None
    for item in result.get("content", []):
        text = item.get("text", "")
        try:
            return json.loads(text)
        except (TypeError, ValueError):
            continue
    return None


def _build_live(
    *,
    source: str,
    symbol: str,
    price: float,
    mark_price: float,
    funding_rate: float,
    oi_contracts: float,
    quote_volume: float,
    volume_24h: float,
    price_change_pct: float,
    bids: list,
    asks: list,
) -> dict:
    def levels(pairs):
        out = []
        for price_str, qty_str in pairs or []:
            try:
                out.append((float(price_str), float(qty_str)))
            except (TypeError, ValueError):
                continue
        return out

    bid_levels = levels(bids)
    ask_levels = levels(asks)
    bid_depth = sum(p * q for p, q in bid_levels)
    ask_depth = sum(p * q for p, q in ask_levels)
    best_bid = bid_levels[0][0] if bid_levels else 0.0
    best_ask = ask_levels[0][0] if ask_levels else 0.0
    mid = (best_bid + best_ask) / 2 if best_bid and best_ask else price
    spread_pct = abs(best_ask - best_bid) / mid if mid else 0.0
    mark = mark_price or price
    return {
        "source": source,
        "symbol": symbol,
        "price": price,
        "mark_price": mark,
        "funding_rate": funding_rate,
        "open_interest_contracts": oi_contracts,
        "open_interest_usd": oi_contracts * mark,
        "quote_volume_24h": quote_volume,
        "volume_24h": volume_24h,
        "price_change_pct_24h": price_change_pct,
        "depth_usd": min(bid_depth, ask_depth),
        "spread_pct": spread_pct,
        "best_bid": best_bid,
        "best_ask": best_ask,
    }


def _fetch_mcp(symbol: str) -> Optional[dict]:
    ticker = mcp_execute("futures_usds.symbolPriceTicker", {"symbol": symbol}, 10)
    mark = mcp_execute("futures_usds.markPrice", {"symbol": symbol}, 11)
    oi = mcp_execute("futures_usds.openInterest", {"symbol": symbol}, 12)
    stats = mcp_execute(
        "futures_usds.ticker24hrPriceChangeStatistics", {"symbol": symbol}, 13
    )
    book = mcp_execute(
        "futures_usds.orderBook", {"symbol": symbol, "limit": 20}, 14
    )
    if not ticker or not mark or not book:
        return None
    return _build_live(
        source="mcp",
        symbol=symbol,
        price=float(ticker.get("price") or 0),
        mark_price=float(mark.get("markPrice") or 0),
        funding_rate=float(mark.get("lastFundingRate") or 0),
        oi_contracts=float((oi or {}).get("openInterest") or 0),
        quote_volume=float((stats or {}).get("quoteVolume") or 0),
        volume_24h=float((stats or {}).get("volume") or 0),
        price_change_pct=float((stats or {}).get("priceChangePercent") or 0),
        bids=book.get("bids", []),
        asks=book.get("asks", []),
    )


def _fetch_rest(symbol: str) -> Optional[dict]:
    def get(path: str) -> dict:
        r = requests.get(BINANCE_FAPI + path, timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
        return r.json()

    premium = get(f"/fapi/v1/premiumIndex?symbol={symbol}")
    ticker = get(f"/fapi/v1/ticker/24hr?symbol={symbol}")
    oi = get(f"/fapi/v1/openInterest?symbol={symbol}")
    book = get(f"/fapi/v1/depth?symbol={symbol}&limit=20")
    return _build_live(
        source="rest",
        symbol=symbol,
        price=float(ticker.get("lastPrice") or 0),
        mark_price=float(premium.get("markPrice") or 0),
        funding_rate=float(premium.get("lastFundingRate") or 0),
        oi_contracts=float(oi.get("openInterest") or 0),
        quote_volume=float(ticker.get("quoteVolume") or 0),
        volume_24h=float(ticker.get("volume") or 0),
        price_change_pct=float(ticker.get("priceChangePercent") or 0),
        bids=book.get("bids", []),
        asks=book.get("asks", []),
    )


def fetch_live(symbol: str) -> Optional[dict]:
    """Fetch authoritative USD-M futures data, MCP first then REST fallback."""
    live = _fetch_mcp(symbol)
    if live:
        return live
    try:
        return _fetch_rest(symbol)
    except Exception as e:
        sys.stderr.write(f"[mcp] REST fallback failed for {symbol}: {e}\n")
        return None


def _rel_diff(a: float, b: float) -> float:
    return abs(a - b) / max(abs(a), abs(b), 1e-12)


def verify_candidate(candidate: dict, scanner_coin: dict) -> tuple[bool, str, dict]:
    """Verify a scanner finalist against live Binance data before opening."""
    symbol = candidate.get("symbol", "")
    live = fetch_live(symbol)
    if not live:
        return False, "authoritative data unavailable", {}

    reasons = []
    scanner_price = float(scanner_coin.get("mark_price") or 0)
    if scanner_price <= 0:
        reasons.append(f"scanner price missing: {scanner_price}")
    elif _rel_diff(live["price"], scanner_price) > PRICE_TOLERANCE:
        reasons.append(
            f"price moved {scanner_price:.6g} -> {live['price']:.6g} "
            f"({_rel_diff(live['price'], scanner_price):.1%})"
        )

    scanner_funding = float(candidate.get("funding") or 0)
    if abs(live["funding_rate"] - scanner_funding) > FUNDING_TOLERANCE:
        reasons.append(
            f"funding {scanner_funding:.5%} -> {live['funding_rate']:.5%}"
        )

    scanner_chg = float(scanner_coin.get("price_change_pct") or 0)
    if abs(live["price_change_pct_24h"] - scanner_chg) > CHG_TOLERANCE_PP:
        reasons.append(
            f"24h change {scanner_chg:.1f}% -> "
            f"{live['price_change_pct_24h']:.1f}%"
        )

    scanner_volume = float(scanner_coin.get("volume_24h") or 0)
    if scanner_volume > 0 and (
        _rel_diff(live["quote_volume_24h"], scanner_volume) > VOLUME_TOLERANCE
    ):
        reasons.append(
            f"volume {scanner_volume:,.0f} -> "
            f"{live['quote_volume_24h']:,.0f}"
        )

    # Scanner field is contract count, not USD notional; compare like-for-like.
    scanner_oi = float(scanner_coin.get("open_interest_usd") or 0)
    if scanner_oi > 0 and (
        _rel_diff(live["open_interest_contracts"], scanner_oi) > OI_TOLERANCE
    ):
        reasons.append(
            f"OI {scanner_oi:,.0f} -> "
            f"{live['open_interest_contracts']:,.0f} contracts"
        )
    if live["open_interest_usd"] < MIN_OI_USD:
        reasons.append(
            f"OI USD ${live['open_interest_usd']:,.0f} < ${MIN_OI_USD:,.0f}"
        )

    if live["depth_usd"] < MIN_DEPTH_USD:
        reasons.append(
            f"depth ${live['depth_usd']:,.0f} < ${MIN_DEPTH_USD:,.0f}"
        )
    if live["spread_pct"] > MAX_SPREAD_PCT:
        reasons.append(
            f"spread {live['spread_pct']:.3%} > {MAX_SPREAD_PCT:.2%}"
        )

    summary = {
        "source": live["source"],
        "price": live["price"],
        "funding_rate": live["funding_rate"],
        "open_interest_usd": live["open_interest_usd"],
        "quote_volume_24h": live["quote_volume_24h"],
        "depth_usd": live["depth_usd"],
        "spread_pct": live["spread_pct"],
    }
    if reasons:
        return False, "; ".join(reasons), summary
    return (
        True,
        f"{live['source']} verified price={live['price']:.6g} "
        f"depth=${live['depth_usd']:,.0f}",
        summary,
    )
