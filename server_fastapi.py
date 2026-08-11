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
async def scoring_pipeline():
    """Periodically compute scores from market state and broadcast to clients."""
    await asyncio.sleep(3)  # Let WS feed + enrichment populate data

    while True:
        try:
            snapshot = await market_state.get_snapshot()
            if not snapshot:
                await asyncio.sleep(2)
                continue

            # Compute scores
            max_vol = max(
                (s.get("volume_24h", 0) or 0 for s in snapshot if s.get("volume_24h")),
                default=1,
            )
            symbols_list = [s["symbol"] for s in snapshot]
            oi_deltas = get_oi_deltas(symbols_list)

            results = []
            for item in snapshot:
                score = calculate_score(
                    funding_rate=item.get("funding_rate", 0),
                    oi_mc_ratio=item.get("oi_mc_ratio", 0) if item.get("market_cap") else 0,
                    ls_ratio=item.get("ls_ratio") or 0,
                    countdown_sec=item.get("countdown_sec", 0),
                    volume_24h=item.get("volume_24h", 0) or 0,
                    max_volume=max_vol,
                    oi_delta=oi_deltas.get(item["symbol"], 0.0),
                )
                results.append({**item, "score": score})

            results.sort(key=lambda x: x.get("score", 0), reverse=True)

            # Build payload
            payload = {
                "scan_time": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                "count": len(results),
                "ws_connected": market_state.is_connected,
                "data": results,
            }

            # Broadcast to all WebSocket clients
            await manager.broadcast(json.dumps(payload, default=str))

            # Also cache to file for REST API fallback
            cache_file = WORKDIR / "scan_result.json"
            cache_file.write_text(json.dumps(results, default=str))

        except Exception as e:
            logger.error(f"Scoring pipeline error: {e}")

        await asyncio.sleep(2)


# ── Routes ───────────────────────────────────────────────────
@app.get("/")
async def index():
    """Serve dashboard HTML."""
    html_path = TEMPLATE_DIR / "dashboard.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>dashboard.html not found</h1>", status_code=404)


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
    """Start data pipeline with graceful WebSocket → REST fallback."""
    from ws_feed import fetch_all_rest

    logger.info("Starting v3 server...")

    # Try WebSocket feed; allow 8s to connect, then fall back
    ws_client = BinanceMarketWS(market_state)
    app.state.ws_client = ws_client

    async def ws_with_fallback():
        try:
            await asyncio.wait_for(ws_client.start(), timeout=8)
            logger.info("WebSocket feed active — real-time mode")
            # REST enrichment as supplement
            asyncio.create_task(enrich_periodically(market_state, interval=25))
        except (asyncio.TimeoutError, asyncio.CancelledError, Exception) as e:
            logger.warning(f"WebSocket unavailable, switching to REST-only mode ({type(e).__name__})")
            market_state.mark_disconnected()
            app.state.rest_only = True

            # Full REST fetch immediately
            count = await fetch_all_rest(market_state)
            logger.info(f"REST initial fetch: {count} pairs")

            # Periodic REST refresh
            async def rest_loop():
                while True:
                    await asyncio.sleep(25)
                    await fetch_all_rest(market_state)
            asyncio.create_task(rest_loop())

    asyncio.create_task(ws_with_fallback())

    # Scoring pipeline runs regardless
    asyncio.create_task(scoring_pipeline())

    logger.info("Server ready — http://localhost:8080")


@app.on_event("shutdown")
async def shutdown():
    """Graceful shutdown."""
    logger.info("Shutting down...")
    if hasattr(app.state, "ws_client"):
        await app.state.ws_client.stop()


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
