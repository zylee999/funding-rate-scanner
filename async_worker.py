#!/usr/bin/env python3
"""
Async scan worker — uses aiohttp for concurrent API calls.
3-5x faster than the synchronous version.
Requires: pip install aiohttp
"""
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone

import aiohttp

# ── Constants ──────────────────────────────────────────────
BINANCE_FUTURES_INFO = "https://fapi.binance.com/fapi/v1/exchangeInfo"
BINANCE_PREMIUM_INDEX = "https://fapi.binance.com/fapi/v1/premiumIndex"
BINANCE_OPEN_INTEREST = "https://fapi.binance.com/fapi/v1/openInterest"
BINANCE_TICKER_24HR = "https://fapi.binance.com/fapi/v1/ticker/24hr"
BINANCE_LONG_SHORT = "https://fapi.binance.com/futures/data/globalLongShortAccountRatio"
BINANCE_DEPTH = "https://fapi.binance.com/fapi/v1/depth"
COINPAPRIKA_API = "https://api.coinpaprika.com/v1"
COINGECKO_API = "https://api.coingecko.com/api/v3"

USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) FundingScanner/2.0"
TIMEOUT = aiohttp.ClientTimeout(total=20)
CONCURRENCY = 15

# ── Async fetchers ─────────────────────────────────────────
async def _retry(session, url, params=None, max_retries=3):
    """Exponential backoff retry for aiohttp GET."""
    last_err = None
    for attempt in range(max_retries + 1):
        try:
            async with session.get(url, params=params) as resp:
                if resp.status == 429:
                    raise Exception(f"429 rate limited: {url}")
                resp.raise_for_status()
                return await resp.json()
        except Exception as e:
            last_err = e
            if attempt < max_retries:
                delay = 1.0 * (2 ** attempt)
                sys.stderr.write(f"  retry {attempt+1}/{max_retries} for {url[:50]} in {delay:.0f}s\n")
                await asyncio.sleep(delay)
    raise last_err


async def fetch_symbols(session):
    data = await _retry(session, BINANCE_FUTURES_INFO)
    symbols = []
    for s in data["symbols"]:
        if s["quoteAsset"] == "USDT" and s["contractType"] == "PERPETUAL" and s["status"] == "TRADING":
            symbols.append(s["symbol"])
    return sorted(symbols)


async def fetch_premium(session):
    data = await _retry(session, BINANCE_PREMIUM_INDEX)
    return {item["symbol"]: item for item in data}


async def fetch_tickers(session):
    data = await _retry(session, BINANCE_TICKER_24HR)
    return {item["symbol"]: item for item in data}


async def fetch_oi(session, symbol, sem):
    async with sem:
        await asyncio.sleep(0.02)  # rate limit: ~50 req/s with 15 concurrency
        try:
            data = await _retry(session, BINANCE_OPEN_INTEREST, params={"symbol": symbol})
            return symbol, float(data["openInterest"])
        except Exception:
            return symbol, 0.0


async def fetch_ls(session, symbol, sem):
    async with sem:
        await asyncio.sleep(0.08)  # rate limit: avoid L/S 403
        try:
            data = await _retry(session, BINANCE_LONG_SHORT, params={"symbol": symbol, "period": "5m", "limit": 1})
            return symbol, float(data[0].get("longShortRatio", 0)) if data else 0.0
        except Exception:
            return symbol, 0.0


async def fetch_depth(session, symbol, sem):
    async with sem:
        try:
            data = await _retry(session, BINANCE_DEPTH, params={"symbol": symbol, "limit": 10})
            bids = [(float(b[0]), float(b[1])) for b in data.get("bids", [])]
            asks = [(float(a[0]), float(a[1])) for a in data.get("asks", [])]
            if not bids or not asks:
                return symbol, {"bid_depth_0_5pct": 0.0, "ask_depth_0_5pct": 0.0}
            best_bid = bids[0][0]
            best_ask = asks[0][0]
            bid_threshold = best_bid * 0.995
            ask_threshold = best_ask * 1.005
            bid_depth = sum(qty * price for price, qty in bids if price >= bid_threshold)
            ask_depth = sum(qty * price for price, qty in asks if price <= ask_threshold)
            return symbol, {
                "bid_depth_0_5pct": round(bid_depth, 2),
                "ask_depth_0_5pct": round(ask_depth, 2),
            }
        except Exception:
            return symbol, {"bid_depth_0_5pct": 0.0, "ask_depth_0_5pct": 0.0}


async def fetch_mc_coinpaprika(session):
    data = await _retry(session, f"{COINPAPRIKA_API}/tickers")
    symbol_mc = {}
    for ticker in data:
        sym = ticker.get("symbol", "").upper()
        mc = ticker.get("quotes", {}).get("USD", {}).get("market_cap", 0) or 0
        if sym and mc > 0:
            symbol_mc[sym] = mc
    return symbol_mc


async def fetch_mc_coingecko(session, symbols):
    # CoinGecko free API is fragile — try but don't block on it
    try:
        coins_resp = await _retry(session, f"{COINGECKO_API}/coins/list")
    except Exception:
        return {}

    symbol_to_id = {}
    for coin in coins_resp:
        sym = coin["symbol"].upper()
        if sym not in symbol_to_id:
            symbol_to_id[sym] = coin["id"]

    result = {}
    base_symbols = {s.replace("USDT", ""): s for s in symbols}
    ids = []
    id_to_symbol = {}
    for base, full_sym in base_symbols.items():
        if base in symbol_to_id:
            cid = symbol_to_id[base]
            ids.append(cid)
            id_to_symbol[cid] = full_sym

    if not ids:
        return {}

    for i in range(0, len(ids), 250):
        chunk = ",".join(ids[i:i+250])
        try:
            data = await _retry(session, f"{COINGECKO_API}/coins/markets", params={
                "vs_currency": "usd", "ids": chunk, "order": "market_cap_desc",
                "per_page": 250, "page": 1, "sparkline": "false"
            })
            for coin in data:
                if coin["id"] in id_to_symbol:
                    result[id_to_symbol[coin["id"]]] = coin.get("market_cap", 0) or 0
        except Exception:
            pass

    return result


# ── Main ───────────────────────────────────────────────────
async def scan_async():
    t0 = time.time()
    connector = aiohttp.TCPConnector(limit=CONCURRENCY)
    sem = asyncio.Semaphore(CONCURRENCY)

    async with aiohttp.ClientSession(
        headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT, connector=connector
    ) as session:

        # Phase 1: Fetch symbols + premium + tickers concurrently
        sys.stderr.write("[async] Phase 1: symbols + premium + tickers...\n")
        symbols, premium, tickers = await asyncio.gather(
            fetch_symbols(session), fetch_premium(session), fetch_tickers(session)
        )
        sys.stderr.write(f"  {len(symbols)} symbols, {len(premium)} premiums, {len(tickers)} tickers\n")

        # Phase 2: Market caps (CoinPaprika first, faster)
        sys.stderr.write("[async] Phase 2: market caps...\n")
        mc_paprika = await fetch_mc_coinpaprika(session)
        mc_cg = {}
        if len(mc_paprika) < len(symbols) * 0.5:
            sys.stderr.write("  CoinPaprika coverage low, trying CoinGecko...\n")
            mc_cg = await fetch_mc_coingecko(session, symbols)

        market_caps = {}  # paprika wins by default
        mc_source = ""
        for symbol in symbols:
            base = symbol.replace("USDT", "")
            if base in mc_paprika:
                market_caps[symbol] = mc_paprika[base]
                mc_source = "CP"
        for symbol in symbols:
            if symbol not in market_caps and symbol in mc_cg:
                market_caps[symbol] = mc_cg[symbol]
                if not mc_source:
                    mc_source = "CG"

        sys.stderr.write(f"  {len(market_caps)} market caps (source: {mc_source or 'none'})\n")

        # Phase 3: OI + L/S concurrently (per-symbol, semaphore-limited)
        sys.stderr.write(f"[async] Phase 3: OI + L/S ({len(symbols)} symbols)...\n")
        oi_tasks = [fetch_oi(session, s, sem) for s in symbols]
        ls_tasks = [fetch_ls(session, s, sem) for s in symbols]

        oi_results = dict(await asyncio.gather(*oi_tasks))
        ls_results = dict(await asyncio.gather(*ls_tasks))
        sys.stderr.write(f"  OI: {sum(1 for v in oi_results.values() if v > 0)}, L/S: {sum(1 for v in ls_results.values() if v > 0)}\n")

        # Depth for the same top-30 set as the sync worker, with a tight semaphore.
        top_by_rate = sorted(
            symbols,
            key=lambda s: abs(float((premium.get(s, {}) or {}).get("lastFundingRate", 0) or 0)),
            reverse=True,
        )[:30]
        depth_sem = asyncio.Semaphore(3)
        depth_tasks = [fetch_depth(session, s, depth_sem) for s in top_by_rate]
        depth_map = dict(await asyncio.gather(*depth_tasks))

    # Build result using shared scoring module
    from scoring import calculate_score, get_oi_deltas, validate_market_data

    now_ms = int(time.time() * 1000)
    symbols_list = [s for s in symbols]
    oi_deltas = get_oi_deltas(symbols_list)

    result = []
    max_vol = 1
    for symbol in symbols:
        premium_item = premium.get(symbol, {})
        ticker_item = tickers.get(symbol, {})
        mc = market_caps.get(symbol, 0.0)
        oi = oi_results.get(symbol, 0.0)
        ls = ls_results.get(symbol, 0.0)

        mark_price = float(premium_item.get("markPrice", 0) or 0)
        funding_rate = float(premium_item.get("lastFundingRate", 0) or 0)
        next_funding_time = int(premium_item.get("nextFundingTime", 0) or 0)
        volume_24h = float(ticker_item.get("quoteVolume", 0) or 0)
        price_change_pct = float(ticker_item.get("priceChangePercent", 0) or 0)

        max_vol = max(max_vol, volume_24h)

        oi_mc_ratio = oi / mc if mc > 0 and oi > 0 else 0.0
        countdown_sec = max(0, (next_funding_time - now_ms) // 1000) if next_funding_time > 0 else 0
        hours = countdown_sec // 3600
        minutes = (countdown_sec % 3600) // 60
        countdown_str = f"{hours}h{minutes:02d}m" if countdown_sec > 0 else "--"
        apr = funding_rate * 3 * 365 * 100
        oi_delta = oi_deltas.get(symbol, 0.0)

        result.append({
            "symbol": symbol, "mark_price": mark_price,
            "funding_rate": round(funding_rate, 6),
            "funding_rate_pct": round(funding_rate * 100, 4),
            "market_cap": mc, "mc_source": mc_source,
            "open_interest_usd": oi,
            "oi_mc_ratio": round(oi_mc_ratio, 4),
            "oi_mc_pct": round(oi_mc_ratio * 100, 1),
            "volume_24h": volume_24h,
            "price_change_pct": round(price_change_pct, 2),
            "countdown": countdown_str,
            "countdown_sec": countdown_sec,
            "apr": round(apr, 1),
            "ls_ratio": round(ls, 2) if ls > 0 else None,
            "oi_delta": oi_delta if oi_delta else None,
            "_fr": funding_rate,
            "_oi_mc": oi_mc_ratio,
            "_od": oi_delta,
            "_ls": ls,
            "_oi": oi,
            "_depth_bid": depth_map.get(symbol, {}).get("bid_depth_0_5pct", 0.0),
            "_depth_ask": depth_map.get(symbol, {}).get("ask_depth_0_5pct", 0.0),
            "_vol_1h": abs(price_change_pct) / 100 / (24 ** 0.5),
        })

    # Post-process: compute DBS-powered scores with max_vol
    import history
    for r in result:
        data_ok, data_reason = validate_market_data(
            r["market_cap"], r["volume_24h"], r.get("_oi_mc", 0.0)
        )
        if not data_ok:
            r.pop("_fr", None)
            r.pop("_oi_mc", None)
            r.pop("_od", None)
            r.pop("_ls", None)
            r.pop("_oi", None)
            r.pop("_depth_bid", None)
            r.pop("_depth_ask", None)
            r.pop("_vol_1h", None)
            r["score"] = 0.0
            r["market_state"] = "N"
            r["dbs"] = 0.0
            r["data_invalid"] = True
            r["data_invalid_reason"] = data_reason
            continue

        oi_z = history.get_oi_zscore(r["symbol"], r.pop("_oi"))
        lsr_dev = history.get_lsr_deviation(r["symbol"], r.pop("_ls"))
        score, state, dbs = calculate_score(
            funding_rate=r.pop("_fr"),
            oi_mc_ratio=r.pop("_oi_mc"),
            ls_ratio=r.get("ls_ratio") or 0,
            countdown_sec=r["countdown_sec"],
            volume_24h=r["volume_24h"],
            max_volume=max_vol,
            oi_delta=r.pop("_od", 0.0),
            oi_zscore=oi_z,
            lsr_deviation=lsr_dev,
            depth_bid=r.pop("_depth_bid", 0.0),
            depth_ask=r.pop("_depth_ask", 0.0),
            volatility_1h=r.pop("_vol_1h", 0.0),
        )
        r["score"] = score
        r["market_state"] = state
        r["dbs"] = dbs
        r["data_invalid"] = False
        r["data_invalid_reason"] = None

    result.sort(key=lambda x: x["score"], reverse=True)
    elapsed = time.time() - t0
    sys.stderr.write(f"[async] Done in {elapsed:.1f}s — {len(result)} pairs\n")

    json_output = json.dumps(result)
    print(json_output)

    # Save to history + alerts (non-blocking)
    try:
        import history
        history.save_scan(result)
    except Exception:
        pass
    try:
        import alerts
        alerts.check_and_alert(result)
    except Exception:
        pass

    return json_output


if __name__ == "__main__":
    asyncio.run(scan_async())
