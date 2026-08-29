# Load .env for API keys
import os as _os
_env_file = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), ".env")
if _os.path.exists(_env_file):
    for _line in open(_env_file).read().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            _os.environ.setdefault(_k.strip(), _v.strip())

"""Standalone scanner — outputs only JSON to stdout (Rich console goes to stderr)."""
import json, os, sys, threading as _threading, time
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
    # Local market-cap cache as a third fallback so OI/MC does not vanish
    # when both third-party APIs are down.
    try:
        mc_cache_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mc_cache.json")
        if os.path.exists(mc_cache_file):
            with open(mc_cache_file) as _f:
                _cache = json.load(_f)
            for _sym in symbols:
                if _sym not in mc and _cache.get(_sym):
                    mc[_sym] = _cache[_sym]
                    src = "CACHE"
        if mc:
            with open(mc_cache_file, "w") as _f:
                json.dump(mc, _f)
    except Exception:
        pass
    coins = build_coin_data(symbols, premium, tickers, mc, src)
    enrich_open_interest(coins)

    # Fetch Long/Short ratios for top 30 (by |funding_rate|), 60s deadline
    import sys as _sys
    _sys.stderr.write("  Binance: fetching long/short ratios (top 30, 60s deadline)...\n")
    symbol_to_coin = {c.symbol: c for c in coins}
    ls_results = {}
    ls_symbols = sorted(coins, key=lambda c: abs(c.funding_rate), reverse=True)[:30]
    from concurrent.futures import wait as _cf_wait
    with ThreadPoolExecutor(max_workers=15) as executor:
        futures = {executor.submit(fetch_binance_long_short_ratio, c.symbol, "5m"): c.symbol for c in ls_symbols}
        done, _ = _cf_wait(futures, timeout=60)
        for future in done:
            try:
                sym, ratio = future.result()
                if ratio > 0:
                    ls_results[sym] = ratio
            except:
                pass

    # Backfill missing L/S from the last snapshot so missing live data does not
    # silently zero out a 20% scoring component for most symbols.
    try:
        import history
        _last = history.get_latest_snapshot()
        _ls_fallback = {
            r.get("symbol"): r.get("ls_ratio")
            for r in _last
            if r.get("ls_ratio")
        }
        for _c in coins:
            if _c.symbol not in ls_results or ls_results.get(_c.symbol, 0) <= 0:
                _v = _ls_fallback.get(_c.symbol)
                if _v:
                    ls_results[_c.symbol] = float(_v)
    except Exception as _e:
        _sys.stderr.write(f"  L/S history backfill failed (non-fatal): {_e}\n")

    # Fetch orderbook depth for top coins (prevents slippage on low-liquidity pairs)
    _sys.stderr.write("  Binance: fetching depth for top coins (rate-limited)...\n")
    depth_data = {}
    top_by_rate = sorted(coins, key=lambda c: abs(c.funding_rate), reverse=True)[:30]
    _depth_sem = _threading.Semaphore(3)
    def _rate_limited_depth(symbol):
        with _depth_sem:
            time.sleep(0.05)
            return fetch_orderbook_depth(symbol)
    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = {executor.submit(_rate_limited_depth, c.symbol): c.symbol for c in top_by_rate}
        for future in as_completed(futures):
            try:
                sym = futures[future]
                depth_data[sym] = future.result()
            except:
                pass

    # Calculate scores and metrics using shared scoring module
    from scoring import calculate_score, get_oi_deltas, validate_market_data

    now_ms = int(time.time() * 1000)
    max_vol = max((c.volume_24h for c in coins if c.volume_24h > 0), default=1)

    # Get OI changes from history (new metric)
    symbols_list = [c.symbol for c in coins]
    oi_deltas = get_oi_deltas(symbols_list)
    if oi_deltas:
        _sys.stderr.write(f"  OI delta data: {len(oi_deltas)} symbols\n")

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

        # OI delta
        oi_delta = oi_deltas.get(c.symbol, 0.0)

        # DBS inputs: OI z-score and LSR deviation from history
        oi_z = 0.0
        lsr_dev = 0.0
        try:
            import history
            oi_z = history.get_oi_zscore(c.symbol, c.open_interest_usd)
            lsr_dev = history.get_lsr_deviation(c.symbol, ls_ratio)
        except Exception:
            pass

        data_ok, data_reason = validate_market_data(
            c.market_cap, c.volume_24h, c.oi_mc_ratio
        )
        if not data_ok:
            score, market_state, dbs = 0.0, "N", 0.0
        else:
            # Composite score using shared module (v4: returns score, state, dbs)
            volatility_1h = abs(c.price_change_pct) / 100 / (24 ** 0.5)
            score, market_state, dbs = calculate_score(
                funding_rate=c.funding_rate,
                oi_mc_ratio=c.oi_mc_ratio,
                ls_ratio=ls_ratio,
                countdown_sec=countdown_sec,
                volume_24h=c.volume_24h,
                max_volume=max_vol,
                oi_delta=oi_delta,
                oi_zscore=oi_z,
                lsr_deviation=lsr_dev,
                depth_bid=depth_data.get(c.symbol, {}).get("bid_depth_0_5pct", 0),
                depth_ask=depth_data.get(c.symbol, {}).get("ask_depth_0_5pct", 0),
                volatility_1h=volatility_1h,
            )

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
            "market_state": market_state,
            "dbs": dbs,
            "data_invalid": not data_ok,
            "data_invalid_reason": data_reason if not data_ok else None,
            "oi_delta": oi_delta if oi_delta else None,
            "scanned_at": round(time.time(), 3),
        })

    # Sort by score descending
    result.sort(key=lambda x: x["score"], reverse=True)
    json_output = json.dumps(result)
    print(json_output)

    # Save to SQLite history
    try:
        import history
        history.save_scan(result)
    except Exception as e:
        _sys.stderr.write(f"  history save failed (non-fatal): {e}\n")

    # Trigger alerts if configured
    try:
        import alerts
        alerted = alerts.check_and_alert(result)
        if alerted:
            _sys.stderr.write(f"  alerts sent for: {', '.join(alerted)}\n")
    except Exception as e:
        _sys.stderr.write(f"  alerts failed (non-fatal): {e}\n")
except Exception as e:
    _sys.stderr.write(f"scan_worker error: {e}\n")
    # Fallback: convert history rows to full worker format (incl. DBS fields)
    try:
        import history
        data = history.get_latest_snapshot()
        if data:
            rows = []
            now_ms = int(time.time() * 1000)
            for r in data:
                ft = int(r.get("next_funding_time", 0) or 0)
                cd = max(0, (ft - now_ms) // 1000) if ft > 0 else int(r.get("countdown_sec", 0) or 0)
                h, m = cd // 3600, (cd % 3600) // 60
                rows.append({
                    "symbol": r.get("symbol", ""),
                    "mark_price": r.get("mark_price", 0),
                    "funding_rate": r.get("funding_rate", 0),
                    "funding_rate_pct": r.get("funding_rate_pct", round((r.get("funding_rate") or 0) * 100, 4)),
                    "market_cap": r.get("market_cap", 0),
                    "mc_source": r.get("mc_source", ""),
                    "open_interest_usd": r.get("open_interest_usd", 0),
                    "oi_mc_ratio": r.get("oi_mc_ratio", 0),
                    "oi_mc_pct": round((r.get("oi_mc_ratio") or 0) * 100, 1),
                    "volume_24h": r.get("volume_24h", 0),
                    "price_change_pct": r.get("price_change_pct", 0),
                    "countdown": f"{h}h{m:02d}m" if cd > 0 else "--",
                    "countdown_sec": cd,
                    "apr": r.get("apr", 0),
                    "ls_ratio": r.get("ls_ratio"),
                    "score": r.get("score", 0),
                    "market_state": r.get("market_state", "N"),
                    "dbs": r.get("dbs", 0.0),
                    "oi_delta": None,
                    # Use the snapshot's REAL scan time (from scans.scanned_at).
                    # Re-stamping with time.time() would launder an old DB
                    # snapshot into "fresh" and bypass the autotrade freshness
                    # gate; a missing/unparseable time becomes 0.0 (epoch 0),
                    # which the gate treats as maximally stale.
                    "scanned_at": history.scan_time_to_epoch(r.get("scanned_at")),
                })
            print(json.dumps(rows))
        else:
            print(json.dumps({"error": str(e)}))
    except:
        print(json.dumps({"error": str(e)}))
