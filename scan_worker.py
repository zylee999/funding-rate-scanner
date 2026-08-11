"""Standalone scanner — outputs only JSON to stdout (Rich console goes to stderr)."""
import json, os, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import funding_scanner
funding_scanner.console.file = sys.stderr

from funding_scanner import *

try:
    symbols = fetch_binance_usdt_symbols()
    premium = fetch_binance_premium_index()
    tickers = fetch_binance_24hr_tickers()
    mc, src = {}, ""
    try: mc = fetch_market_caps_coinpaprika(symbols); src = "CP"
    except: pass
    if not mc:
        try: mc = fetch_market_caps_coingecko(symbols); src = "CG"
        except: pass
    coins = build_coin_data(symbols, premium, tickers, mc, src)
    enrich_open_interest(coins)

    # Fetch Long/Short ratios concurrently
    import sys as _sys
    _sys.stderr.write("  Binance: fetching long/short ratios (parallel)...\n")
    symbol_to_coin = {c.symbol: c for c in coins}
    ls_results = {}
    with ThreadPoolExecutor(max_workers=30) as executor:
        futures = {executor.submit(fetch_binance_long_short_ratio, c.symbol, "5m"): c.symbol for c in coins}
        for future in as_completed(futures):
            try:
                sym, ratio = future.result()
                ls_results[sym] = ratio
            except:
                pass

    # Calculate scores and metrics
    now_ms = int(time.time() * 1000)
    max_vol = max((c.volume_24h for c in coins if c.volume_24h > 0), default=1)
    max_score = 0

    result = []
    for c in coins:
        # Countdown to next funding
        next_time = c.next_funding_time
        countdown_sec = max(0, (next_time - now_ms) // 1000) if next_time > 0 else 0
        hours = countdown_sec // 3600
        minutes = (countdown_sec % 3600) // 60
        countdown_str = f"{hours}h{minutes:02d}m" if countdown_sec > 0 else "--"

        # Annualized APR: funding_rate * 3 settlements/day * 365 days
        apr = c.funding_rate * 3 * 365 * 100

        # Long/Short ratio
        ls_ratio = ls_results.get(c.symbol, 0)

        # Composite score — balanced 0-100 scale
        funding_score = min(abs(c.funding_rate) * 120, 1.0)  # 0.83% → 1.0
        oi_score = min(c.oi_mc_ratio / 3, 1.0)  # 300% → 1.0
        vol_score = min(c.volume_24h / max_vol * 8, 0.5)  # 6.25% of max → 0.5
        ls_score = 0.0
        if ls_ratio > 0:
            # Very one-sided positioning, capped
            ls_score = min(abs(ls_ratio - 1) * 0.15, 0.3)  # ratio 3.0 → 0.3 capped
        score = round((funding_score * 0.45 + oi_score * 0.25 + vol_score * 0.15 + ls_score) * 100, 1)

        result.append({
            "symbol": c.symbol, "mark_price": c.mark_price,
            "funding_rate": round(c.funding_rate, 6),
            "funding_rate_pct": round(c.funding_rate * 100, 4),
            "market_cap": c.market_cap, "mc_source": c.mc_source,
            "open_interest_usd": c.open_interest_usd,
            "oi_mc_ratio": round(c.oi_mc_ratio, 4),
            "oi_mc_pct": round(c.oi_mc_ratio * 100, 1),
            "volume_24h": c.volume_24h,
            "price_change_pct": round(c.price_change_pct, 2),
            "countdown": countdown_str,
            "countdown_sec": countdown_sec,
            "apr": round(apr, 1),
            "ls_ratio": round(ls_ratio, 2) if ls_ratio > 0 else None,
            "score": score,
        })

    # Sort by score descending
    result.sort(key=lambda x: x["score"], reverse=True)
    sys.stdout.write(json.dumps(result) + "\n")
except Exception as e:
    sys.stdout.write(json.dumps({"error": str(e)}) + "\n")
