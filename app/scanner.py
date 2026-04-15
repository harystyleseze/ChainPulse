from __future__ import annotations

"""Token discovery scanner.

Runs a background loop that discovers new token candidates from:
1. Trending tokens per chain (GET /v2/tokens/trending)
2. Launchpad/platform tokens (GET /v2/tokens/platform)
3. Ranked tokens by topic (GET /v2/ranks)

Deduplicates by (address, chain) and skips recently analyzed tokens.
Feeds new candidates to the analyzer.
"""

import asyncio
import logging
import os
from typing import Any

from app import config, db
from app import ave_client

logger = logging.getLogger(__name__)

# Tracks tokens already seen in the current session to avoid redundant API calls
_seen_tokens: set[tuple[str, str]] = set()


def _extract_tokens(response: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract token records from various AVE API response shapes.

    The API returns tokens in different structures depending on the endpoint:
    - /v2/tokens/trending: data.data (list) or data (list)
    - /v2/tokens/platform: data (list)
    - /v2/ranks: data (list)
    - /v2/tokens (search): data (list)

    Each token record has at minimum: address (or token_address), chain, symbol.
    """
    if not response or "error" in response:
        return []

    data = response.get("data")
    if data is None:
        return []

    # Handle nested data.data (trending endpoint wraps in pagination)
    if isinstance(data, dict):
        inner = data.get("data")
        if isinstance(inner, list):
            data = inner
        else:
            # Try other common nesting patterns
            tokens = data.get("tokens") or data.get("items") or data.get("list")
            if isinstance(tokens, list):
                data = tokens
            else:
                return []

    if not isinstance(data, list):
        return []

    results = []
    for item in data:
        if not isinstance(item, dict):
            continue

        # Normalize address field (different endpoints use different names)
        # Verified from live API: trending uses "token", platform uses "token",
        # search uses "address", ranks uses "address"
        address = (
            item.get("address")
            or item.get("token")
            or item.get("token_address")
            or item.get("tokenAddress")
            or item.get("contract")
            or ""
        )
        chain = item.get("chain", "")
        symbol = item.get("symbol") or item.get("token_symbol") or ""
        name = item.get("name") or item.get("token_name") or ""

        if not address or not chain:
            continue

        # Filter to blockchain chains only (skip stocks, forex, etc.)
        # Verified: trading is supported on bsc, eth, base, solana
        CRYPTO_CHAINS = {"bsc", "eth", "base", "solana", "tron", "polygon",
                         "arbitrum", "avalanche", "sui", "ton", "aptos",
                         "optimism", "fantom", "cronos", "mantle", "linea",
                         "scroll", "zksync", "manta", "blast", "monad"}
        if chain.lower() not in CRYPTO_CHAINS:
            continue

        results.append({
            "address": address,
            "chain": chain,
            "symbol": symbol,
            "name": name,
        })

    return results


async def _scan_trending() -> list[dict]:
    """Fetch trending tokens from each configured chain."""
    candidates = []
    for chain in config.SCAN_CHAINS:
        try:
            resp = await ave_client.get_trending(chain, page_size=20)
            tokens = _extract_tokens(resp)
            candidates.extend(tokens)
            logger.debug("Trending %s: %d tokens", chain, len(tokens))
        except Exception:
            logger.exception("Error scanning trending for %s", chain)
    return candidates


async def _scan_platforms() -> list[dict]:
    """Fetch tokens from configured launchpad/platform tags."""
    candidates = []
    for platform in config.SCAN_PLATFORMS:
        try:
            resp = await ave_client.get_platform_tokens(platform, limit=20)
            tokens = _extract_tokens(resp)
            candidates.extend(tokens)
            logger.debug("Platform %s: %d tokens", platform, len(tokens))
        except Exception:
            logger.exception("Error scanning platform %s", platform)
    return candidates


async def _scan_ranks() -> list[dict]:
    """Fetch tokens from configured rank topics."""
    candidates = []
    for topic in config.SCAN_TOPICS:
        try:
            resp = await ave_client.get_ranks(topic)
            tokens = _extract_tokens(resp)
            candidates.extend(tokens)
            logger.debug("Ranks %s: %d tokens", topic, len(tokens))
        except Exception:
            logger.exception("Error scanning ranks topic %s", topic)
    return candidates


async def discover() -> list[dict[str, Any]]:
    """Run a full discovery cycle. Returns deduplicated new candidates.

    Skips tokens that:
    - Were already seen in this session
    - Were analyzed within ANALYSIS_CACHE_TTL_SECONDS
    """
    # Gather candidates from all sources
    all_candidates = []
    all_candidates.extend(await _scan_trending())
    all_candidates.extend(await _scan_platforms())
    all_candidates.extend(await _scan_ranks())

    # Deduplicate and filter
    new_candidates = []
    for token in all_candidates:
        key = (token["address"], token["chain"])

        # Skip if already seen in this session
        if key in _seen_tokens:
            continue
        _seen_tokens.add(key)

        # Skip if recently analyzed (check DB)
        if await db.was_recently_analyzed(token["address"], token["chain"]):
            continue

        new_candidates.append(token)

        # Cap to avoid exhausting rate limits
        if len(new_candidates) >= config.MAX_CANDIDATES_PER_SCAN:
            break

    logger.info(
        "Discovery cycle: %d total, %d new candidates (capped at %d)",
        len(all_candidates), len(new_candidates), config.MAX_CANDIDATES_PER_SCAN,
    )
    return new_candidates


async def _load_demo_signals():
    """Load demo signals from fixture file and store in DB."""
    import json as _json
    from app import db as _db
    from app.main import broadcast_event

    demo_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "data", "demo_signals.json",
    )
    if not os.path.exists(demo_path):
        logger.warning("Demo mode: %s not found, scanner idle", demo_path)
        return

    with open(demo_path) as f:
        signals = _json.load(f)

    logger.info("Demo mode: loading %d signals from fixture", len(signals))
    for s in signals:
        signal_id = await _db.insert_signal(
            address=s["address"], chain=s["chain"],
            symbol=s.get("symbol", ""), name=s.get("name", ""),
            score=s["score"], level=s["level"],
            risk_level=s.get("risk_level", "UNKNOWN"),
            honeypot=s.get("honeypot", False),
            buy_tax=s.get("buy_tax", 0), sell_tax=s.get("sell_tax", 0),
            top10_concentration=s.get("top10_concentration", 0),
            holder_count=s.get("holder_count", 0),
            tvl=s.get("tvl", 0), mcap=s.get("mcap", 0),
            volume_24h=s.get("volume_24h", 0),
            price_usd=s.get("price_usd", 0),
            price_change_24h=s.get("price_change_24h", 0),
            reasons=s.get("reasons", []),
            rejection_reason=s.get("rejection_reason", ""),
        )
        broadcast_event("signal_new", {"signal": {**s, "signal_id": signal_id}})
        await asyncio.sleep(0.3)  # Stagger for visual effect in dashboard


async def run_loop():
    """Background loop: discover → analyze → auto-trade, repeating.

    This function is meant to be run as an asyncio task from main.py.
    Imports are delayed to avoid circular dependencies.
    """
    from app import analyzer, trader
    from app.main import broadcast_event

    # Demo mode: load fixtures and sleep
    if config.DEMO_MODE:
        logger.info("Scanner running in DEMO MODE (no API calls)")
        await _load_demo_signals()
        # Stay alive but don't scan
        while True:
            await asyncio.sleep(3600)

    logger.info(
        "Scanner started: chains=%s, interval=%ds",
        config.SCAN_CHAINS, config.SCAN_INTERVAL_SECONDS,
    )

    while True:
        try:
            candidates = await discover()
            for token in candidates:
                try:
                    result = await analyzer.analyze_and_store(
                        address=token["address"],
                        chain=token["chain"],
                        symbol=token.get("symbol", ""),
                        name=token.get("name", ""),
                    )

                    # Broadcast new signal to SSE clients
                    broadcast_event("signal_new", {"signal": result})

                    # Auto-trade if conditions are met
                    await trader.check_and_auto_trade(result)

                except Exception:
                    logger.exception(
                        "Error analyzing %s on %s",
                        token.get("symbol", token["address"][:12]),
                        token["chain"],
                    )
        except asyncio.CancelledError:
            logger.info("Scanner stopped")
            return
        except Exception:
            logger.exception("Scanner cycle error")

        await asyncio.sleep(config.SCAN_INTERVAL_SECONDS)
