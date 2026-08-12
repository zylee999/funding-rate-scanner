#!/usr/bin/env python3
"""
FastAPI server with WebSocket real-time push.
Replaces the static HTTP server with low-latency bidirectional communication.

Architecture:
  ws_feed.py → MarketState (shared memory) → server_fastapi.py → WebSocket → dashboard
"""
import asyncio
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import aiohttp
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

# Local modules
from ws_feed import MarketState, BinanceMarketWS, enrich_periodically
from rate_limiter import get_limiter
from scoring import calculate_score, get_oi_deltas

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] server: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("server")

WORKDIR = Path(__file__).parent
TEMPLATE_DIR = WORKDIR / "templates"

# ── App ──────────────────────────────────────────────────────
app = FastAPI(title="Funding Rate Scanner v3", docs_url=None, redoc_url=None)


# ── WebSocket connection manager ─────────────────────────────
class ConnectionManager:
    def __init__(self):
        self.active: list[WebSocket] = []

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self.active.append(ws)
        logger.info(f"WS client connected ({len(self.active)} total)")

    def disconnect(self, ws: WebSocket):
        if ws in self.active:
            self.active.remove(ws)
        logger.info(f"WS client disconnected ({len(self.active)} total)")

    async def broadcast(self, message: str):
        dead = []
        for ws in self.active:
            try:
                await ws.send_text(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)


manager = ConnectionManager()

# ── Shared market state ──────────────────────────────────────
market_state = MarketState()


# ── Scoring pipeline (runs every 2s) ─────────────────────────


@app.get("/api/latest")
async def api_latest():
    """REST fallback: return latest cached scan."""
    cache_file = WORKDIR / "scan_result.json"
    if cache_file.exists():
        data = json.loads(cache_file.read_text())
        return JSONResponse({"data": data, "count": len(data), "scan_time": ""})
    return JSONResponse({"data": [], "count": 0, "scan_time": ""})


@app.get("/health")
async def health():
    """Health check."""
    return JSONResponse({
        "status": "ok",
        "ws_connected": market_state.is_connected,
        "pairs": market_state.pair_count,
        "ws_clients": len(manager.active),
    })


@app.websocket("/ws/live")
async def ws_live(websocket: WebSocket):
    """WebSocket endpoint for real-time data push."""
    await manager.connect(websocket)
    try:
        while True:
            # Keep connection alive, receive client pings
            data = await websocket.receive_text()
            if data == "ping":
                await websocket.send_text("pong")
            elif data == "trigger_enrich":
                # Client can request immediate enrichment
                await enrich_periodically.__wrapped__(market_state) if False else None
    except WebSocketDisconnect:
        manager.disconnect(websocket)
    except Exception:
        manager.disconnect(websocket)


# ── Startup / Shutdown ───────────────────────────────────────
@app.on_event("startup")
async def startup():
    """Clean pipeline: scan_worker for full data, premiumIndex for real-time refresh."""
    import subprocess as sp

    logger.info("Starting v4 server...")

    # In-memory cache of latest scan
    _scan_cache: list[dict] = []
    _cache_lock = asyncio.Lock()

    # 1. Full scan every 30 min
    async def scan_loop():
        nonlocal _scan_cache
        worker_path = os.path.join(WORKDIR, "scan_worker.py")
        await asyncio.sleep(2)

        while True:
            try:
                logger.info("Running full scan...")
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, worker_path,
                    stdout=sp.PIPE, stderr=sp.PIPE,
                    cwd=str(WORKDIR)
                )
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(), timeout=150
                )
                if proc.returncode == 0 and stdout.strip():
                    data = json.loads(stdout)
                    if isinstance(data, list) and len(data) > 0:
                        async with _cache_lock:
                            _scan_cache = data
                        logger.info(f"Scan complete: {len(data)} pairs")
                    else:
                        logger.warning("Empty scan result")
                else:
                    logger.error(f"scan_worker failed: {stderr.decode()[:200] if stderr else '?'}")
            except asyncio.TimeoutError:
                logger.error("scan_worker timed out")
            except Exception as e:
                logger.error(f"Scan loop error: {e}")
            await asyncio.sleep(1800)

    asyncio.create_task(scan_loop())

    # 2. Refresh funding/price/countdown every 10s from premiumIndex
    async def premium_refresh():
        nonlocal _scan_cache
        import aiohttp as _aiohttp
        url = "https://fapi.binance.com/fapi/v1/premiumIndex"
        await asyncio.sleep(5)

        while True:
            try:
                timeout = _aiohttp.ClientTimeout(total=10)
                async with _aiohttp.ClientSession(
                    connector=_aiohttp.TCPConnector(ssl=False), timeout=timeout
                ) as session:
                    async with session.get(url) as resp:
                        if resp.status != 200:
                            raise Exception(f"premiumIndex returned {resp.status}")
                        premium = {x["symbol"]: x for x in await resp.json()}

                async with _cache_lock:
                    if not _scan_cache:
                        await asyncio.sleep(10)
                        continue
                    now_ms = int(time.time() * 1000)
                    for row in _scan_cache:
                        sym = row["symbol"]
                        p = premium.get(sym)
                        if not p:
                            continue
                        row["mark_price"] = float(p.get("markPrice", 0) or 0)
                        row["funding_rate"] = float(p.get("lastFundingRate", 0) or 0)
                        row["funding_rate_pct"] = round(row["funding_rate"] * 100, 4)
                        ft = int(p.get("nextFundingTime", 0) or 0)
                        cd = max(0, (ft - now_ms) // 1000) if ft > 0 else 0
                        h, m = cd // 3600, (cd % 3600) // 60
                        row["countdown_sec"] = cd
                        row["countdown"] = f"{h}h{m:02d}m" if cd > 0 else "--"
                        row["apr"] = round(row["funding_rate"] * 3 * 365 * 100, 1)
                logger.debug(f"Premium refreshed for {len(_scan_cache)} pairs")
            except Exception as e:
                logger.error(f"premium refresh error: {e}")
            await asyncio.sleep(10)

    asyncio.create_task(premium_refresh())

    # 3. Broadcast + cache every 2s
    async def broadcaster():
        nonlocal _scan_cache
        await asyncio.sleep(5)
        while True:
            try:
                payload = None
                async with _cache_lock:
                    if _scan_cache:
                        payload = {
                            "scan_time": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                            "count": len(_scan_cache),
                            "data": _scan_cache,
                        }
                if payload:
                    await manager.broadcast(json.dumps(payload, default=str))
                    (WORKDIR / "scan_result.json").write_text(
                        json.dumps(payload["data"], default=str)
                    )
            except Exception as e:
                logger.error(f"broadcast error: {e}")
            await asyncio.sleep(2)

    asyncio.create_task(broadcaster())
    logger.info("Server ready — v4 (http://localhost:8080)")


@app.on_event("shutdown")
async def shutdown():
    """Graceful shutdown."""
    logger.info("Shutting down...")
    if hasattr(app.state, "ws_client") and app.state.ws_client is not None:
        try:
            await app.state.ws_client.stop()
        except Exception:
            pass


# ── CLI ────────────────────────────────────────────────────
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Funding Scanner v3 — FastAPI Server")
    parser.add_argument("--host", default="0.0.0.0", help="Bind host")
    parser.add_argument("--port", type=int, default=8080, help="Bind port")
    parser.add_argument("--reload", action="store_true", help="Enable auto-reload (dev)")
    args = parser.parse_args()

    print(f"\n  🚀 Funding Scanner v3 — http://localhost:{args.port}\n")
    uvicorn.run(
        "server_fastapi:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level="info",
    )
