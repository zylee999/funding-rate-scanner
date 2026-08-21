#!/usr/bin/env python3
"""
Binance WebSocket real-time data feed.
Subscribes to !markPrice@arr for all-market mark price + funding rate stream.
Maintains in-memory state shared with the FastAPI server.
"""
import asyncio
import json
import logging
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Optional

import aiohttp
import websockets
import ssl

# SSL context: keep certificate verification enabled (certifi when available).
def _create_ssl_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()

_ssl_context = _create_ssl_context()

from rate_limiter import get_limiter

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("ws_feed")

# ── Shared state (accessed by FastAPI server) ─────────────────
class MarketState:
    """Thread-safe in-memory market data store."""

    def __init__(self):
        self.data: dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self.last_update: float = 0
        self.pair_count: int = 0
        self.is_connected: bool = False
        self.connection_age: float = 0
        self._start_time: float = 0

    async def update_batch(self, items: list[dict]):
        async with self._lock:
            for item in items:
                symbol = item.get("s", "")
                if not symbol or not symbol.endswith("USDT"):
                    continue
                funding_rate = float(item.get("r", 0) or 0)
                mark_price = float(item.get("p", 0) or 0)
                next_funding_time = int(item.get("T", 0) or 0)
                index_price = float(item.get("i", 0) or 0)

                self.data[symbol] = {
                    "symbol": symbol,
                    "mark_price": mark_price,
                    "funding_rate": funding_rate,
                    "funding_rate_pct": round(funding_rate * 100, 4),
                    "next_funding_time": next_funding_time,
                    "index_price": index_price,
                    "updated_at": time.time(),
                }
            self.last_update = time.time()
            self.pair_count = len(self.data)

    async def get_snapshot(self) -> list[dict]:
        async with self._lock:
            return list(self.data.values())


    async def update_premium(self, rows: list[dict]):
        """Update real-time funding/price from premiumIndex REST (one call, all symbols)."""
        async with self._lock:
            for item in rows:
                sym = item.get("symbol", "")
                if not sym or not sym.endswith("USDT"):
                    continue  # only USDT perps (exclude COIN-M)
                entry = self.data.get(sym)
                if entry is None:
                    entry = {"symbol": sym}
                    self.data[sym] = entry
                entry["mark_price"] = float(item.get("markPrice", 0) or 0)
                entry["funding_rate"] = float(item.get("lastFundingRate", 0) or 0)
                entry["funding_rate_pct"] = round(float(item.get("lastFundingRate", 0) or 0) * 100, 4)
                entry["next_funding_time"] = int(item.get("nextFundingTime", 0) or 0)
                entry["index_price"] = float(item.get("indexPrice", 0) or 0)
                entry["updated_at"] = time.time()
            self.last_update = time.time()
            self.pair_count = len(self.data)

    async def merge_scan_data(self, rows: list[dict]):
        """Merge REST scan data into real-time WS state.

        Enriched fields (OI, L/S, MC, volume, depth...) are filled in;
        real-time funding/price from WS are kept as-is (fresher).
        """
        async with self._lock:
            for row in rows:
                sym = row.get("symbol", "")
                if not sym:
                    continue
                entry = self.data.get(sym)
                if entry is None:
                    entry = {"symbol": sym}
                    self.data[sym] = entry
                for k, v in row.items():
                    if k in ("symbol", "mark_price", "funding_rate", "funding_rate_pct", "next_funding_time", "index_price"):
                        continue  # keep WS real-time values
                    entry[k] = v
            self.last_update = time.time()
            self.pair_count = len(self.data)

    async def compute_derived(self):
        """Refresh countdown/APR from real-time next_funding_time."""
        now_ms = int(time.time() * 1000)
        async with self._lock:
            for sym, item in self.data.items():
                ft = int(item.get("next_funding_time", 0) or 0)
                cd = max(0, (ft - now_ms) // 1000) if ft > 0 else 0
                h, m = cd // 3600, (cd % 3600) // 60
                item["countdown_sec"] = cd
                item["countdown"] = f"{h}h{m:02d}m" if cd > 0 else "--"
                item["apr"] = round((item.get("funding_rate") or 0) * 3 * 365 * 100, 1)


    def mark_connected(self):
        self.is_connected = True
        self._start_time = time.time()

    def mark_disconnected(self):
        self.is_connected = False
        self.connection_age = time.time() - self._start_time if self._start_time else 0


# ── WebSocket client ──────────────────────────────────────────
class BinanceMarketWS:
    """Subscribe to Binance fstream !markPrice@arr for real-time data."""

    URI = "wss://fstream.binance.com/ws/!markPrice@arr"
    # Fallback: individual streams if arr fails
    URI_ALT = "wss://fstream.binance.com/stream?streams=!markPrice@arr"

    def __init__(self, state: MarketState):
        self.state = state
        self._running = False
        self._ws: Optional[websockets.WebSocketClientProtocol] = None

    async def start(self):
        """Connect and maintain WebSocket with auto-reconnect."""
        self._running = True
        backoff = 1
        max_backoff = 60

        while self._running:
            try:
                logger.info(f"WebSocket connecting: {self.URI}")
                async with websockets.connect(
                    self.URI,
                    ping_interval=20,
                    ping_timeout=10,
                    close_timeout=5,
                    max_size=2 ** 23,
                    ssl=_ssl_context,
                ) as ws:
                    self._ws = ws
                    self.state.mark_connected()
                    backoff = 1
                    logger.info("WebSocket connected — receiving real-time data")

                    while self._running:
                        try:
                            msg = await asyncio.wait_for(ws.recv(), timeout=30)
                            await self._handle(msg)
                        except asyncio.TimeoutError:
                            # Send ping to keep alive
                            try:
                                await ws.ping()
                            except Exception:
                                break
                        except websockets.ConnectionClosed:
                            logger.warning("WebSocket closed by server")
                            break

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"WebSocket error: {e}")

            self.state.mark_disconnected()
            if self._running:
                logger.info(f"Reconnecting in {backoff}s...")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, max_backoff)

    async def _handle(self, raw: str):
        """Parse Binance markPrice@arr message."""
        try:
            data = json.loads(raw)
            logger.info(f"WS msg received: type={type(data).__name__}, len={len(data) if isinstance(data, list) else 1}")
            if isinstance(data, list):
                await self.state.update_batch(data)
            elif isinstance(data, dict):
                # Handle wrapped stream format
                stream_data = data.get("data", data)
                if isinstance(stream_data, list):
                    await self.state.update_batch(stream_data)
        except json.JSONDecodeError:
            pass
        except Exception as e:
            logger.error(f"Message parse error: {e}")

    async def stop(self):
        self._running = False
        if self._ws:
            await self._ws.close()


# ── Periodic REST enrichment ──────────────────────────────────
async def enrich_periodically(state: MarketState, interval: int = 30):
    """
    Periodically fetch OI, volume, L/S, market cap via REST.
    These aren't available via WebSocket, so we enrich in background.
    """
    logger.info(f"REST enrichment starting (every {interval}s)")
    await asyncio.sleep(5)  # Let WS populate first

    while True:
        try:
            await _enrich_once(state)
        except Exception as e:
            logger.error(f"Enrichment failed: {e}")
        await asyncio.sleep(interval)



async def fetch_all_rest(state: MarketState) -> int:
    """Full REST data pull — used when WebSocket is unavailable.
    Returns number of pairs fetched.
    """
    timeout = aiohttp.ClientTimeout(total=60, connect=10)
    limiter = get_limiter()

    async with aiohttp.ClientSession(
        headers={"User-Agent": "Mozilla/5.0 FundingScanner/3.0"},
        connector=aiohttp.TCPConnector(limit=30, ssl=_ssl_context),
        timeout=timeout,
    ) as session:

        # Phase 1: Fetch symbols + premium index + 24hr tickers concurrently
        async def get_json(url, params=None):
            try:
                await limiter.acquire(weight=1)
                async with session.get(url, params=params) as resp:
                    await limiter.update_from_header(dict(resp.headers))
                    if resp.status == 200:
                        return await resp.json()
            except Exception:
                pass
            return None

        logger.info("REST full fetch: symbols + premium + tickers...")
        exchange_info, premium_data, ticker_data = await asyncio.gather(
            get_json("https://fapi.binance.com/fapi/v1/exchangeInfo"),
            get_json("https://fapi.binance.com/fapi/v1/premiumIndex"),
            get_json("https://fapi.binance.com/fapi/v1/ticker/24hr"),
        )

        if not premium_data:
            logger.error("REST fetch failed: no premium data")
            return 0

        # Filter USDT perpetuals
        symbols = []
        if exchange_info:
            for s in exchange_info.get("symbols", []):
                if (s.get("quoteAsset") == "USDT"
                        and s.get("contractType") == "PERPETUAL"
                        and s.get("status") == "TRADING"):
                    symbols.append(s["symbol"])

        premium_map = {item["symbol"]: item for item in (premium_data or [])}
        ticker_map = {item["symbol"]: item for item in (ticker_data or [])}
        if not symbols:
            symbols = sorted(premium_map.keys())

        # Phase 2: OI for all pairs (batched, limited concurrency)
        logger.info(f"REST full fetch: OI for {len(symbols)} pairs...")
        sem = asyncio.Semaphore(30)
        oi_map = {}

        async def fetch_oi(sym):
            async with sem:
                try:
                    await limiter.acquire(weight=1)
                    async with session.get(
                        "https://fapi.binance.com/fapi/v1/openInterest",
                        params={"symbol": sym}
                    ) as resp:
                        await limiter.update_from_header(dict(resp.headers))
                        if resp.status == 200:
                            d = await resp.json()
                            oi_map[sym] = float(d.get("openInterest", 0) or 0)
                except Exception:
                    pass

        await asyncio.gather(*[fetch_oi(s) for s in symbols])

        # Phase 3: Build state
        now_ms = int(time.time() * 1000)
        async with state._lock:
            for sym in symbols:
                p = premium_map.get(sym, {})
                t = ticker_map.get(sym, {})
                ft = int(p.get("nextFundingTime", 0) or 0)
                cd_sec = max(0, (ft - now_ms) // 1000) if ft > 0 else 0
                h, m = cd_sec // 3600, (cd_sec % 3600) // 60

                state.data[sym] = {
                    "symbol": sym,
                    "mark_price": float(p.get("markPrice", 0) or 0),
                    "funding_rate": float(p.get("lastFundingRate", 0) or 0),
                    "funding_rate_pct": round(float(p.get("lastFundingRate", 0) or 0) * 100, 4),
                    "next_funding_time": ft,
                    "open_interest_usd": oi_map.get(sym, 0),
                    "volume_24h": float(t.get("quoteVolume", 0) or 0),
                    "price_change_pct": round(float(t.get("priceChangePercent", 0) or 0), 2),
                    "countdown_sec": cd_sec,
                    "countdown": f"{h}h{m:02d}m" if cd_sec > 0 else "--",
                    "apr": round(float(p.get("lastFundingRate", 0) or 0) * 3 * 365 * 100, 1),
                    "updated_at": time.time(),
                }
            state.last_update = time.time()
            state.pair_count = len(state.data)
            state.is_connected = True  # REST mode is "connected"

    logger.info(f"REST full fetch done: {state.pair_count} pairs")
    return state.pair_count


async def _enrich_once(state: MarketState):
    """One cycle of REST enrichment."""
    snapshot = await state.get_snapshot()
    if not snapshot:
        return

    symbols = [s["symbol"] for s in snapshot]
    logger.info(f"Enriching {len(symbols)} pairs via REST...")

    timeout = aiohttp.ClientTimeout(total=30)

    limiter = get_limiter()
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=20, ssl=_ssl_context), timeout=timeout) as session:
        # Fetch open interest for all pairs concurrently
        oi_data = {}
        sem = asyncio.Semaphore(20)

        async def fetch_oi(sym):
            async with sem:
                try:
                    url = f"https://fapi.binance.com/fapi/v1/openInterest"
                    await limiter.acquire(weight=1)
                    async with session.get(url, params={"symbol": sym}) as resp:
                        await limiter.update_from_header(dict(resp.headers))
                        if resp.status == 200:
                            data = await resp.json()
                            oi_data[sym] = float(data.get("openInterest", 0) or 0)
                except Exception:
                    pass

        await asyncio.gather(*[fetch_oi(s) for s in symbols])

        # Fetch 24hr tickers
        tickers = {}
        try:
            await limiter.acquire(weight=1)
            async with session.get("https://fapi.binance.com/fapi/v1/ticker/24hr") as resp:
                await limiter.update_from_header(dict(resp.headers))
                if resp.status == 200:
                    data = await resp.json()
                    tickers = {item["symbol"]: item for item in data}
        except Exception:
            pass

    # Update state with enriched data
    async with state._lock:
        for sym, item in state.data.items():
            if sym in oi_data:
                item["open_interest_usd"] = oi_data[sym]

            if sym in tickers:
                t = tickers[sym]
                item["volume_24h"] = float(t.get("quoteVolume", 0) or 0)
                item["price_change_pct"] = round(float(t.get("priceChangePercent", 0) or 0), 2)

            # Compute countdown
            ft = item.get("next_funding_time", 0)
            if ft > 0:
                now_ms = int(time.time() * 1000)
                item["countdown_sec"] = max(0, (ft - now_ms) // 1000)
                h = item["countdown_sec"] // 3600
                m = (item["countdown_sec"] % 3600) // 60
                item["countdown"] = f"{h}h{m:02d}m"
            else:
                item["countdown_sec"] = 0
                item["countdown"] = "--"

            # APR
            item["apr"] = round(item.get("funding_rate", 0) * 3 * 365 * 100, 1)


# ── CLI ────────────────────────────────────────────────────
async def main():
    state = MarketState()

    ws_client = BinanceMarketWS(state)
    enrich_task = asyncio.create_task(enrich_periodically(state, interval=25))

    try:
        await ws_client.start()
    except KeyboardInterrupt:
        logger.info("Shutting down...")
    finally:
        enrich_task.cancel()
        await ws_client.stop()


if __name__ == "__main__":
    asyncio.run(main())
