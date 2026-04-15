from __future__ import annotations

"""Protected proxy wallet trading engine.

Executes trades with mandatory auto-sell protection.
Every trade gets stop-loss + take-profit + trailing stop — no exceptions.

Uses verified AVE endpoints:
  - POST /v1/thirdParty/chainWallet/getAmountOut  → quote (dry-run)
  - POST /v1/thirdParty/tx/sendSwapOrder           → market order + autoSellConfig
  - GET  /v1/thirdParty/tx/getSwapOrder            → order status confirmation

Risk management (hardcoded, not configurable via API):
  - Max concurrent positions: config.MAX_CONCURRENT_POSITIONS
  - Auto-sell protection: mandatory on every trade
  - Only trades STRONG_BUY signals (score >= 75)
  - Only trades when AUTO_TRADE_ENABLED=true
"""

import asyncio
import logging
from typing import Any

from app import config, db
from app import ave_client

logger = logging.getLogger(__name__)


async def preflight_check(signal: dict) -> tuple[bool, str]:
    """Validate all conditions before executing a trade.

    Returns (ok, reason).
    """
    # Auto-trade must be enabled
    if not config.AUTO_TRADE_ENABLED:
        return False, "Auto-trade is disabled (set AUTO_TRADE_ENABLED=true)"

    # Proxy wallet must be configured
    if not config.PROXY_WALLET_ASSETS_ID:
        return False, "No proxy wallet configured (set PROXY_WALLET_ASSETS_ID)"

    # Signal must be STRONG_BUY
    level = signal.get("level", "")
    score = signal.get("score", 0)
    if level != "STRONG_BUY" or score < config.AUTO_TRADE_MIN_SCORE:
        return False, f"Signal level {level} (score {score}) below threshold"

    # Position count check
    active_count = await db.count_active_positions()
    if active_count >= config.MAX_CONCURRENT_POSITIONS:
        return False, (
            f"Max positions reached: {active_count}/{config.MAX_CONCURRENT_POSITIONS}"
        )

    # Chain must be supported for trading
    chain = signal.get("chain", "")
    if chain not in config.DEFAULT_BUY_AMOUNT:
        return False, f"Chain '{chain}' not supported for trading"

    return True, ""


async def execute_trade(signal: dict) -> dict[str, Any]:
    """Execute a protected buy trade for a signal.

    Flow:
    1. Preflight checks
    2. Get quote (dry-run preview)
    3. Place market order with mandatory auto-sell config
    4. Store trade in DB
    5. Poll for order confirmation
    6. Create position record

    Returns a dict with trade details or error.
    """
    # ── Preflight ──
    ok, reason = await preflight_check(signal)
    if not ok:
        logger.warning("Trade preflight failed: %s", reason)
        return {"error": reason}

    chain = signal.get("chain", "")
    token_address = signal.get("address", "")
    if not chain or not token_address:
        return {"error": "Signal missing chain or address"}
    symbol = signal.get("symbol") or token_address[:8]
    signal_id = signal.get("signal_id") or signal.get("id") or 0
    assets_id = config.PROXY_WALLET_ASSETS_ID
    in_token = config.NATIVE_TOKEN.get(chain)
    in_amount = config.DEFAULT_BUY_AMOUNT.get(chain)
    if not in_token or not in_amount:
        return {"error": f"Chain '{chain}' not configured for trading"}

    logger.info("Executing trade: BUY %s on %s, amount=%s", symbol, chain, in_amount)

    # ── Step 1: Quote (dry-run) ──
    quote = await ave_client.get_quote(
        chain=chain,
        in_amount=in_amount,
        in_token=in_token,
        out_token=token_address,
        swap_type="buy",
    )
    if "error" in quote:
        logger.error("Quote failed: %s", quote["error"])
        return {"error": f"Quote failed: {quote['error']}"}

    estimated_out = quote.get("data", {}).get("estimateOut", "0")
    logger.info("Quote: estimated output = %s", estimated_out)

    # ── Step 2: Market order with auto-sell ──
    order_result = await ave_client.market_order(
        chain=chain,
        assets_id=assets_id,
        in_token=in_token,
        out_token=token_address,
        in_amount=in_amount,
        swap_type="buy",
        slippage="500",
        use_mev=True,
        auto_sell_config=config.AUTO_SELL_CONFIG,
        auto_gas="average",
    )
    if "error" in order_result:
        logger.error("Market order failed: %s", order_result["error"])
        return {"error": f"Order failed: {order_result['error']}"}

    order_id = order_result.get("data", {}).get("id", "")
    if not order_id:
        logger.error("No order ID in response: %s", order_result)
        return {"error": "No order ID in response"}

    logger.info("Order placed: %s", order_id)

    # ── Step 3: Store trade in DB ──
    trade_id = await db.insert_trade(
        signal_id=signal_id,
        order_id=order_id,
        assets_id=assets_id,
        chain=chain,
        token_address=token_address,
        symbol=symbol,
        side="buy",
        in_amount=in_amount,
        auto_sell_rules=config.AUTO_SELL_CONFIG,
    )

    # ── Step 4: Poll for confirmation ──
    confirmed = await _poll_order_status(chain, order_id, trade_id)

    # ── Step 5: Create position if confirmed ──
    if confirmed:
        price_usd = signal.get("price_usd", 0)
        await db.insert_position(
            trade_id=trade_id,
            token_address=token_address,
            chain=chain,
            symbol=symbol,
            entry_price_usd=price_usd,
            quantity=estimated_out,
        )
        logger.info("Position opened for %s on %s", symbol, chain)

    return {
        "trade_id": trade_id,
        "order_id": order_id,
        "chain": chain,
        "token": token_address,
        "symbol": symbol,
        "estimated_out": estimated_out,
        "auto_sell_rules": config.AUTO_SELL_CONFIG,
        "confirmed": confirmed,
    }


async def _poll_order_status(chain: str, order_id: str,
                             trade_id: int, max_attempts: int = 10,
                             interval: float = 3.0) -> bool:
    """Poll get-swap-orders until confirmed or error.

    Verified response fields from /v1/thirdParty/tx/getSwapOrder:
      - status: generated / sent / confirmed / error
      - txPriceUsd, txHash, inAmount, outAmount, errorMessage
    """
    for attempt in range(max_attempts):
        await asyncio.sleep(interval)

        result = await ave_client.get_swap_orders(chain, order_id)
        if "error" in result:
            logger.warning("Poll attempt %d error: %s", attempt + 1, result["error"])
            continue

        orders = result.get("data", [])
        if not isinstance(orders, list) or not orders:
            continue

        order = orders[0]
        status = order.get("status", "")

        if status == "confirmed":
            tx_hash = order.get("txHash", "")
            tx_price = order.get("txPriceUsd", "")
            out_amount = order.get("outAmount", "")
            await db.update_trade_status(
                trade_id=trade_id,
                status="confirmed",
                tx_hash=tx_hash,
                tx_price_usd=tx_price,
                out_amount=out_amount,
            )
            logger.info("Order confirmed: tx=%s price=%s", tx_hash, tx_price)
            return True

        if status == "error":
            error_msg = order.get("errorMessage", "Unknown error")
            await db.update_trade_status(
                trade_id=trade_id,
                status="error",
                error_message=error_msg,
            )
            logger.error("Order failed: %s", error_msg)
            return False

        logger.debug("Poll attempt %d: status=%s", attempt + 1, status)

    # Timeout — leave as submitted, don't assume failure
    logger.warning("Order %s: polling timed out after %d attempts", order_id, max_attempts)
    return False


async def check_and_auto_trade(signal: dict):
    """Called by the scanner after each signal. Auto-trades if conditions are met."""
    if not config.AUTO_TRADE_ENABLED:
        return

    if signal.get("level") != "STRONG_BUY":
        return

    result = await execute_trade(signal)
    if "error" in result:
        logger.info("Auto-trade skipped: %s", result["error"])
