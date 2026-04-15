from __future__ import annotations

"""Live price monitor for position P&L tracking.

Runs a background loop that:
1. Gets all active positions from DB
2. Batch-fetches current prices via POST /v2/tokens/price (up to 200 tokens)
3. Updates current_price_usd and unrealized_pnl_pct for each position
4. Broadcasts updates via the SSE event system

Uses 1 AVE endpoint: POST /v2/tokens/price (batch, up to 200 tokens per call).
"""

import asyncio
import logging
from typing import Any

from app import config, db
from app import ave_client

logger = logging.getLogger(__name__)

# Callback for broadcasting SSE events. Set by main.py at startup.
_broadcast_fn = None


def set_broadcast(fn):
    """Register the SSE broadcast function from main.py."""
    global _broadcast_fn
    _broadcast_fn = fn


def _broadcast(event_type: str, data: dict):
    """Broadcast an event to connected SSE clients."""
    if _broadcast_fn:
        _broadcast_fn(event_type, data)


async def update_positions():
    """Fetch current prices and update all active positions.

    Uses the batch price API: POST /v2/tokens/price
    - Accepts up to 200 token IDs per call
    - Format: ["address-chain", ...]
    - EVM addresses auto-lowercased (handled by ave_client)
    """
    positions = await db.get_active_positions()
    if not positions:
        return

    # Build token ID list for batch price fetch
    token_ids = []
    for pos in positions:
        tid = f"{pos['token_address']}-{pos['chain']}"
        if tid not in token_ids:
            token_ids.append(tid)

    if not token_ids:
        return

    # Fetch batch prices
    price_result = await ave_client.get_batch_prices(token_ids)
    if "error" in price_result:
        logger.warning("Batch price fetch failed: %s", price_result["error"])
        return

    # Build price lookup
    price_data = price_result.get("data", {})
    if not isinstance(price_data, dict):
        return

    price_map: dict[str, float] = {}
    for tid, info in price_data.items():
        if isinstance(info, dict):
            price = info.get("price") or info.get("price_usd") or 0
            try:
                price_map[tid.lower()] = float(price)
            except (TypeError, ValueError):
                pass

    # Update each position
    updated_positions = []
    for pos in positions:
        token_addr = pos.get("token_address", "")
        chain = pos.get("chain", "")
        if not token_addr or not chain:
            continue
        tid = f"{token_addr}-{chain}".lower()
        current_price = price_map.get(tid)

        if current_price is None or current_price <= 0:
            continue

        entry_price = pos.get("entry_price_usd", 0)
        try:
            entry_price = float(entry_price)
        except (TypeError, ValueError):
            entry_price = 0.0

        if entry_price > 0:
            pnl_pct = ((current_price - entry_price) / entry_price) * 100
        else:
            pnl_pct = 0.0

        pos_id = pos.get("id")
        if pos_id is not None:
            await db.update_position_price(pos_id, current_price, pnl_pct)

        updated_pos = {**pos, "current_price_usd": current_price, "unrealized_pnl_pct": pnl_pct}
        updated_positions.append(updated_pos)

    if updated_positions:
        _broadcast("positions_update", {"positions": updated_positions})
        logger.debug("Updated %d position prices", len(updated_positions))


async def check_signal_outcomes():
    """Check old signals and record whether the price went up or down.

    Called periodically to track signal accuracy at 1h and 24h checkpoints.
    Uses the batch price API to fetch current prices for signals that
    haven't been checked yet.
    """
    for hours, column in [(1.0, "price_after_1h"), (24.0, "price_after_24h")]:
        try:
            signals = await db.get_signals_needing_outcome(hours, column)
            if not signals:
                continue

            token_ids = list({f"{s['address']}-{s['chain']}" for s in signals})
            if not token_ids:
                continue

            price_result = await ave_client.get_batch_prices(token_ids)
            if "error" in price_result:
                continue

            price_data = price_result.get("data", {})
            if not isinstance(price_data, dict):
                continue

            for signal in signals:
                tid = f"{signal['address']}-{signal['chain']}".lower()
                info = price_data.get(tid)
                if not isinstance(info, dict):
                    continue

                try:
                    current_price = float(info.get("price") or info.get("price_usd") or 0)
                except (TypeError, ValueError):
                    continue

                if current_price <= 0:
                    continue

                entry_price = signal.get("price_usd", 0) or 0
                if entry_price <= 0:
                    continue

                outcome = "win" if current_price > entry_price else "loss"
                await db.update_signal_outcome(signal["id"], column, current_price, outcome)

            logger.debug("Checked %d signal outcomes for %s", len(signals), column)
        except Exception:
            logger.exception("Error checking signal outcomes for %s", column)


async def run_loop():
    """Background loop: poll prices + check signal outcomes.

    This function is meant to be run as an asyncio task from main.py.
    """
    logger.info(
        "Monitor started: interval=%ds", config.PRICE_POLL_INTERVAL_SECONDS
    )

    cycle = 0
    while True:
        try:
            await update_positions()

            # Check signal outcomes every 5th cycle (~2.5 min)
            cycle += 1
            if cycle % 5 == 0:
                await check_signal_outcomes()

        except asyncio.CancelledError:
            logger.info("Monitor stopped")
            return
        except Exception:
            logger.exception("Monitor cycle error")

        await asyncio.sleep(config.PRICE_POLL_INTERVAL_SECONDS)
