from __future__ import annotations

"""ChainPulse — Multi-Chain DeFi Intelligence + Protected Trading.

FastAPI application with:
- Background scanner (token discovery)
- Background monitor (live P&L)
- REST API for signals, positions, trades, status
- SSE endpoint for real-time dashboard updates
- Static file serving for the single-page dashboard
"""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app import config, db, scanner, analyzer, trader, monitor, wss_client, ave_client

# ── Logging ────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("chainpulse")


# ── SSE Event System ───────────────────────────────────────

_sse_subscribers: list[asyncio.Queue] = []


def broadcast_event(event_type: str, data: dict[str, Any]):
    """Push an event to all connected SSE clients."""
    msg = json.dumps({"type": event_type, **data}, default=str)
    for q in list(_sse_subscribers):
        try:
            q.put_nowait(msg)
        except asyncio.QueueFull:
            pass  # Drop if client is slow


# ── Application Lifecycle ──────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup: validate config, init DB, start background tasks."""

    # Validate required config
    if not config.AVE_API_KEY and not config.DEMO_MODE:
        raise RuntimeError(
            "AVE_API_KEY is not set. "
            "Get a free key at https://cloud.ave.ai/register "
            "or set DEMO_MODE=true to run with sample data."
        )

    if config.DEMO_MODE:
        logger.info("DEMO MODE active — using sample data, no API calls")

    logger.info("API plan: %s", config.API_PLAN)
    logger.info("Scan chains: %s", config.SCAN_CHAINS)
    logger.info("Auto-trade: %s", "ENABLED" if config.AUTO_TRADE_ENABLED else "disabled")

    if config.AUTO_TRADE_ENABLED and not config.PROXY_WALLET_ASSETS_ID:
        logger.warning("Auto-trade enabled but PROXY_WALLET_ASSETS_ID not set — trades will fail")

    # Initialize database
    await db.init()

    # Register SSE broadcast with monitor
    monitor.set_broadcast(broadcast_event)

    # Register WSS callbacks
    def _on_wss_price(event: dict):
        """Handle real-time price update from WSS."""
        broadcast_event("wss_price", event)

    def _on_wss_order(event: dict):
        """Handle order status push from WSS."""
        broadcast_event("wss_order", event)
        logger.info(
            "WSS order update: %s %s %s (tx: %s)",
            event.get("swapType"), event.get("status"),
            event.get("chain"), event.get("txHash", "")[:16],
        )

    wss_client.set_callbacks(on_price=_on_wss_price, on_order=_on_wss_order)

    # Start background tasks
    tasks = []
    tasks.append(asyncio.create_task(scanner.run_loop(), name="scanner"))
    tasks.append(asyncio.create_task(monitor.run_loop(), name="monitor"))
    tasks.append(asyncio.create_task(wss_client.run_price_stream(), name="wss_price"))
    tasks.append(asyncio.create_task(wss_client.run_order_stream(), name="wss_orders"))

    logger.info("ChainPulse started — dashboard at http://localhost:8000")

    yield

    # Shutdown
    for t in tasks:
        t.cancel()
    for t in tasks:
        try:
            await t
        except asyncio.CancelledError:
            pass
    await db.close()
    logger.info("ChainPulse stopped")


# ── FastAPI App ────────────────────────────────────────────

app = FastAPI(
    title="ChainPulse",
    description="Multi-Chain DeFi Intelligence + Protected Trading",
    version="1.0.0",
    lifespan=lifespan,
)

# Serve static files (dashboard)
_static_dir = Path(__file__).parent.parent / "static"
if _static_dir.exists():
    app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")


# ── Routes ─────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def dashboard():
    """Serve the single-page dashboard."""
    index_path = _static_dir / "index.html"
    if not index_path.exists():
        return HTMLResponse("<h1>ChainPulse</h1><p>Dashboard not found. Place index.html in static/</p>")
    return HTMLResponse(index_path.read_text())


@app.get("/api/signals")
async def get_signals(limit: int = 50):
    """Get the most recent signals, newest first."""
    signals = await db.get_recent_signals(limit)
    return {"data": signals, "count": len(signals)}


@app.get("/api/positions")
async def get_positions():
    """Get all active positions with live P&L."""
    positions = await db.get_active_positions()
    return {"data": positions, "count": len(positions)}


@app.get("/api/trades")
async def get_trades(limit: int = 50):
    """Get trade history, newest first."""
    trades = await db.get_recent_trades(limit)
    return {"data": trades, "count": len(trades)}


@app.get("/api/status")
async def get_status():
    """System health and configuration summary."""
    return {
        "api_plan": config.API_PLAN,
        "scan_chains": config.SCAN_CHAINS,
        "scan_platforms": config.SCAN_PLATFORMS,
        "scan_topics": config.SCAN_TOPICS,
        "scan_interval_seconds": config.SCAN_INTERVAL_SECONDS,
        "auto_trade_enabled": config.AUTO_TRADE_ENABLED,
        "proxy_wallet": config.PROXY_WALLET_ASSETS_ID or "not configured",
        "auto_sell_rules": config.AUTO_SELL_CONFIG,
        "safety_thresholds": {
            "reject_honeypot": config.REJECT_IF_HONEYPOT,
            "reject_critical_risk": config.REJECT_IF_RISK_CRITICAL,
            "max_tax_pct": config.REJECT_IF_TAX_ABOVE,
            "max_top10_pct": config.REJECT_IF_TOP10_ABOVE,
            "min_tvl_usd": config.REJECT_IF_TVL_BELOW,
        },
        "stats": {
            "total_signals": await db.count_signals(),
            "total_trades": await db.count_trades(),
            "active_positions": await db.count_active_positions(),
        },
        "telemetry": ave_client.get_telemetry(),
    }


@app.get("/api/token/{address}/{chain}")
async def analyze_token(address: str, chain: str):
    """On-demand deep analysis of a single token."""
    result = await analyzer.analyze_and_store(address, chain)
    return {"data": result}


@app.post("/api/quote")
async def get_trade_quote(request: Request):
    """Get a swap quote preview before executing a trade."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    signal_id = body.get("signal_id")
    if not signal_id:
        return JSONResponse({"error": "signal_id required"}, status_code=400)

    signal = await db.get_signal(int(signal_id))
    if not signal:
        return JSONResponse({"error": f"Signal {signal_id} not found"}, status_code=404)

    chain = signal.get("chain", "")
    token_address = signal.get("address", "")
    in_token = config.NATIVE_TOKEN.get(chain, "")
    in_amount = config.DEFAULT_BUY_AMOUNT.get(chain, "0")

    if not in_token or not in_amount:
        return JSONResponse({"error": f"Chain '{chain}' not supported"}, status_code=400)

    quote = await ave_client.get_quote(
        chain=chain, in_amount=in_amount,
        in_token=in_token, out_token=token_address, swap_type="buy",
    )

    native_symbol = {"bsc": "BNB", "eth": "ETH", "base": "ETH", "solana": "SOL"}.get(chain, "?")
    native_decimals = {"bsc": 18, "eth": 18, "base": 18, "solana": 9}.get(chain, 18)
    human_amount = int(in_amount) / (10 ** native_decimals)

    return {
        "data": {
            "signal": signal,
            "quote": quote.get("data", {}),
            "chain": chain,
            "in_token": in_token,
            "in_amount": in_amount,
            "in_amount_human": f"{human_amount:.6f} {native_symbol}",
            "auto_sell_rules": config.AUTO_SELL_CONFIG,
            "wallet_configured": bool(config.PROXY_WALLET_ASSETS_ID),
            "auto_trade_enabled": config.AUTO_TRADE_ENABLED,
        }
    }


@app.post("/api/trade")
async def manual_trade(request: Request):
    """Manually trigger a trade for a specific signal.

    Expects JSON body: {"signal_id": <int>}
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    signal_id = body.get("signal_id")
    if not signal_id:
        return JSONResponse({"error": "signal_id required"}, status_code=400)

    signal = await db.get_signal(int(signal_id))
    if not signal:
        return JSONResponse({"error": f"Signal {signal_id} not found"}, status_code=404)

    result = await trader.execute_trade(signal)

    if "error" in result:
        return JSONResponse({"error": result["error"]}, status_code=400)

    # Broadcast trade event
    broadcast_event("trade_executed", result)

    return {"data": result}


@app.get("/api/events")
async def event_stream():
    """Server-Sent Events endpoint for real-time dashboard updates.

    Events:
    - signal_new: new signal discovered
    - positions_update: position prices updated
    - trade_executed: trade placed
    """
    queue: asyncio.Queue = asyncio.Queue(maxsize=100)
    _sse_subscribers.append(queue)

    async def generate():
        try:
            # Send initial keepalive
            yield ": connected\n\n"
            while True:
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=30.0)
                    yield f"data: {msg}\n\n"
                except asyncio.TimeoutError:
                    # Send keepalive comment to prevent connection timeout
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            if queue in _sse_subscribers:
                _sse_subscribers.remove(queue)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
