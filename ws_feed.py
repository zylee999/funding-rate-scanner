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
                    max_size=2 ** 23,  # 8MB max message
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


async def _enrich_once(state: MarketState):
    """One cycle of REST enrichment."""
    snapshot = await state.get_snapshot()
    if not snapshot:
        return

    symbols = [s["symbol"] for s in snapshot]
    logger.info(f"Enriching {len(symbols)} pairs via REST...")

    connector = aiohttp.TCPConnector(limit=20)
    timeout = aiohttp.ClientTimeout(total=30)

    async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
        # Fetch open interest for all pairs concurrently
        oi_data = {}
        sem = asyncio.Semaphore(20)

        async def fetch_oi(sym):
            async with sem:
                try:
                    url = f"https://fapi.binance.com/fapi/v1/openInterest"
                    async with session.get(url, params={"symbol": sym}) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            oi_data[sym] = float(data.get("openInterest", 0) or 0)
                except Exception:
                    pass

        await asyncio.gather(*[fetch_oi(s) for s in symbols])

        # Fetch 24hr tickers
        tickers = {}
        try:
            async with session.get("https://fapi.binance.com/fapi/v1/ticker/24hr") as resp:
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
