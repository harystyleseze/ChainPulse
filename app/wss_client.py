from __future__ import annotations

"""WebSocket integration for real-time price + order status streams.

Two persistent connections:
A. Price stream (wss://wss.ave-api.xyz)
   - Subscribe: {"method":"subscribe","params":["price", [token_ids]]}
   - Events: real-time price updates for monitored tokens
   - Requires API_PLAN=pro

B. Order stream (wss://bot-api.ave.ai/thirdws)
   - Subscribe: {"method":"subscribe","params":["botswap"]}
   - Events: order confirmed/error/takeprofit/stoploss/trailing
   - Requires AVE_SECRET_KEY

Both auto-reconnect on disconnect (5s backoff, max 3 retries per cycle).
Both broadcast updates via the SSE event system.
Falls back gracefully if WSS is unavailable (non-pro plan, no secret key).

Protocol verified from:
  - ave-cloud-skill/scripts/ave/wss/stream.py (cmd_watch_price)
  - ave-cloud-skill/scripts/ave_trade_wss.py (cmd_watch_orders)
  - ave-cloud-skill/scripts/ave/config.py (WSS_BASE, TRADE_WSS_BASE)
"""

import asyncio
import json
import logging
from typing import Any, Callable

from app import config

logger = logging.getLogger(__name__)

# WSS endpoints (verified from ave.config)
DATA_WSS_URL = "wss://wss.ave-api.xyz"
TRADE_WSS_URL = "wss://bot-api.ave.ai/thirdws"

# Reconnect settings
RECONNECT_DELAY = 5.0
MAX_RECONNECT_ATTEMPTS = 60  # ~5 minutes of retries

# Callbacks registered by main.py
_on_price_update: Callable | None = None
_on_order_update: Callable | None = None

# Current subscription state
_current_token_ids: list[str] = []
_price_ws = None


def set_callbacks(on_price: Callable | None = None,
                  on_order: Callable | None = None):
    """Register callback functions for WSS events."""
    global _on_price_update, _on_order_update
    _on_price_update = on_price
    _on_order_update = on_order


def _parse_price_event(message: str) -> dict | None:
    """Parse a price update from the data WSS stream.

    Expected event shape (verified from data-api-doc.md):
    {
      "type": "price",
      "token_id": "0xabc-eth",
      "price": 0.00042,
      "price_change_5m": 0.8,
      "price_change_1h": -1.2,
      "time": 1710000000
    }

    May arrive nested in result.params or result wrapper.
    """
    try:
        body = json.loads(message)
    except (json.JSONDecodeError, TypeError):
        return None

    if not isinstance(body, dict):
        return None

    # Direct shape
    if body.get("type") == "price":
        return body

    # Nested in result
    for key in ("result", "params", "data"):
        sub = body.get(key)
        if isinstance(sub, dict) and sub.get("type") == "price":
            return sub

    return None


def _parse_order_event(message: str) -> dict | None:
    """Parse an order status push from the trade WSS stream.

    Expected shape (verified from trade-api-doc.md):
    {
      "jsonrpc": "2.0",
      "id": 0,
      "result": {
        "topic": "botswap",
        "msg": {
          "id": "order_id",
          "status": "confirmed",
          "chain": "solana",
          "assetsId": "...",
          "orderType": "swap",
          "swapType": "buy",  // or sell/stoploss/takeprofit/trailing
          "txHash": "...",
          "errorMessage": "",
          "autoSellTriggerHash": ""
        }
      }
    }
    """
    try:
        body = json.loads(message)
    except (json.JSONDecodeError, TypeError):
        return None

    if not isinstance(body, dict):
        return None

    result = body.get("result")
    if isinstance(result, dict) and result.get("topic") == "botswap":
        msg = result.get("msg")
        if isinstance(msg, dict):
            return msg

    return None


async def run_price_stream():
    """Persistent connection to the data WSS for real-time price updates.

    Only runs if API_PLAN=pro (WSS requires pro plan).
    Subscribes to price updates for all tokens in active positions.
    """
    if config.API_PLAN != "pro":
        logger.info("Price WSS skipped: requires API_PLAN=pro (current: %s)", config.API_PLAN)
        return

    if not config.AVE_API_KEY:
        logger.warning("Price WSS skipped: AVE_API_KEY not set")
        return

    attempt = 0
    while attempt < MAX_RECONNECT_ATTEMPTS:
        try:
            import websockets

            headers = {"X-API-KEY": config.AVE_API_KEY}
            logger.info("Price WSS connecting to %s", DATA_WSS_URL)

            async with websockets.connect(
                DATA_WSS_URL,
                additional_headers=headers,
                ping_interval=30,
                ping_timeout=10,
            ) as ws:
                logger.info("Price WSS connected")
                attempt = 0  # Reset on successful connect

                # Subscribe to current token list if any
                if _current_token_ids:
                    await _subscribe_prices(ws, _current_token_ids)

                async for message in ws:
                    event = _parse_price_event(message)
                    if event and _on_price_update:
                        _on_price_update(event)

        except asyncio.CancelledError:
            logger.info("Price WSS stopped")
            return
        except Exception as exc:
            attempt += 1
            logger.warning(
                "Price WSS disconnected (attempt %d/%d): %s",
                attempt, MAX_RECONNECT_ATTEMPTS, exc,
            )
            await asyncio.sleep(RECONNECT_DELAY)

    logger.error("Price WSS gave up after %d attempts", MAX_RECONNECT_ATTEMPTS)


async def run_order_stream():
    """Persistent connection to the trade WSS for order status push.

    Only runs if AVE_SECRET_KEY is configured (proxy wallet required).
    Subscribes to 'botswap' topic for all order updates.
    """
    if not config.AVE_SECRET_KEY:
        logger.info("Order WSS skipped: AVE_SECRET_KEY not set")
        return

    if not config.AVE_API_KEY:
        logger.warning("Order WSS skipped: AVE_API_KEY not set")
        return

    attempt = 0
    while attempt < MAX_RECONNECT_ATTEMPTS:
        try:
            import websockets

            url = f"{TRADE_WSS_URL}?ave_access_key={config.AVE_API_KEY}"
            logger.info("Order WSS connecting to %s", TRADE_WSS_URL)

            async with websockets.connect(
                url,
                ping_interval=30,
                ping_timeout=10,
            ) as ws:
                logger.info("Order WSS connected")
                attempt = 0

                # Subscribe to botswap topic
                await ws.send(json.dumps({
                    "jsonrpc": "2.0",
                    "method": "subscribe",
                    "params": ["botswap"],
                    "id": 0,
                }))
                logger.info("Order WSS subscribed to botswap")

                async for message in ws:
                    event = _parse_order_event(message)
                    if event and _on_order_update:
                        _on_order_update(event)

        except asyncio.CancelledError:
            logger.info("Order WSS stopped")
            return
        except Exception as exc:
            attempt += 1
            logger.warning(
                "Order WSS disconnected (attempt %d/%d): %s",
                attempt, MAX_RECONNECT_ATTEMPTS, exc,
            )
            await asyncio.sleep(RECONNECT_DELAY)

    logger.error("Order WSS gave up after %d attempts", MAX_RECONNECT_ATTEMPTS)


async def _subscribe_prices(ws, token_ids: list[str]):
    """Send a price subscription message to an open WSS connection."""
    if not token_ids:
        return
    msg = json.dumps({
        "jsonrpc": "2.0",
        "method": "subscribe",
        "params": ["price", token_ids],
        "id": 1,
    })
    await ws.send(msg)
    logger.info("Price WSS subscribed to %d token(s)", len(token_ids))


def update_watched_tokens(token_ids: list[str]):
    """Update the list of tokens to watch for price changes.

    Called by monitor.py when active positions change.
    The next reconnect cycle will pick up the new list.
    """
    global _current_token_ids
    _current_token_ids = list(token_ids)
