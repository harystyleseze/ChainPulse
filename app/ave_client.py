from __future__ import annotations

"""Direct Python interface to AVE Cloud API v2.4.0.

Imports async api_get/api_post/trade_get/trade_post from the new ave.http
module. These are natively async — no run_in_executor needed.

When AVE_IN_SERVER=true: uses httpx (truly async, non-blocking)
When AVE_IN_SERVER=false: uses stdlib urllib (blocking inside async facade)

We set AVE_IN_SERVER=true so our FastAPI event loop stays non-blocking.
"""

import asyncio
import json
import logging
import os
import sys
from typing import Any

logger = logging.getLogger(__name__)

# ── Prepare import environment ─────────────────────────────
# Must be set BEFORE importing ave modules so their module-level
# os.environ.get() reads the correct value.
os.environ.setdefault("AVE_IN_SERVER", "true")    # use httpx async path
os.environ.setdefault("AVE_USE_DOCKER", "false")   # skip Docker re-exec

# Add AVE scripts directory to Python path
_scripts_dir = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "ave-cloud-skill", "scripts"
)
if _scripts_dir not in sys.path:
    sys.path.insert(0, _scripts_dir)

# ── Import AVE async functions from the v2.4.0 modular package ──
from ave.http import api_get, api_post, trade_get, trade_post  # noqa: E402

# Timeout for all API calls (seconds)
_API_TIMEOUT = 35


# ── Response parsing ───────────────────────────────────────

def _parse_response(resp) -> dict[str, Any]:
    """Parse an AVE API response into a normalized dict.

    Returns the full body as a dict. On error, returns {"error": "..."}.
    Handles:
    - HTTP errors (4xx/5xx)
    - API-level error status codes
    - Solana txContext → txContent PROD quirk
    - List responses wrapped in {"data": [...]}
    """
    try:
        if resp is None:
            return {"error": "Empty response (None)"}

        status_code = getattr(resp, "status_code", None)
        if status_code is None:
            return {"error": "Response has no status_code"}

        if status_code >= 400:
            raw = ""
            try:
                raw = (resp.text or "")[:500]
            except Exception:
                pass
            if status_code == 429:
                return {"error": "Rate limit exceeded (HTTP 429)", "retryable": True}
            if status_code == 401:
                return {"error": "Invalid API key (HTTP 401). Check AVE_API_KEY."}
            return {"error": f"HTTP {status_code}", "raw": raw}

        body = resp.json()

        if not isinstance(body, dict):
            if isinstance(body, list):
                return {"data": body}
            return {"error": f"Unexpected response type: {type(body).__name__}"}

        # Normalize txContext → txContent (Solana PROD quirk)
        data = body.get("data")
        if isinstance(data, dict) and "txContext" in data and "txContent" not in data:
            data["txContent"] = data["txContext"]

        # Check API-level error status (0, 1, 200 = success)
        status = body.get("status")
        if status is not None and status not in (0, 1, 200):
            msg = body.get("msg", f"API status {status}")
            return {"error": str(msg), "status": status, "raw": body}

        return body

    except json.JSONDecodeError as exc:
        return {"error": f"Invalid JSON: {exc}"}
    except Exception as exc:
        return {"error": f"Parse error: {exc}"}


# ── Telemetry ──────────────────────────────────────────────

import time as _time

_telemetry: dict[str, Any] = {
    "total_calls": 0,
    "by_endpoint": {},
    "errors": 0,
    "total_latency_ms": 0.0,
}


def get_telemetry() -> dict[str, Any]:
    """Return API call telemetry for display in the dashboard."""
    t = _telemetry
    total = max(t["total_calls"], 1)
    return {
        "total_calls": t["total_calls"],
        "unique_endpoints": len(t["by_endpoint"]),
        "avg_latency_ms": round(t["total_latency_ms"] / total),
        "errors": t["errors"],
        "by_endpoint": dict(t["by_endpoint"]),
    }


async def _call(func, *args, **kwargs) -> dict[str, Any]:
    """Call an async AVE API function with timeout, error handling, and telemetry."""
    # Extract endpoint path for telemetry (first positional arg is always the path)
    endpoint = args[0] if args else "unknown"
    start = _time.monotonic()

    try:
        resp = await asyncio.wait_for(func(*args, **kwargs), timeout=_API_TIMEOUT)
        result = _parse_response(resp)
    except asyncio.TimeoutError:
        logger.warning("AVE API call timed out after %ds: %s", _API_TIMEOUT, endpoint)
        result = {"error": f"Request timed out after {_API_TIMEOUT}s", "retryable": True}
    except ConnectionError as exc:
        logger.warning("AVE API connection error on %s: %s", endpoint, exc)
        result = {"error": f"Connection error: {exc}", "retryable": True}
    except Exception as exc:
        logger.exception("AVE API call failed on %s: %s", endpoint, exc)
        result = {"error": str(exc)}

    # Record telemetry
    elapsed_ms = (_time.monotonic() - start) * 1000
    _telemetry["total_calls"] += 1
    _telemetry["total_latency_ms"] += elapsed_ms
    _telemetry["by_endpoint"][endpoint] = _telemetry["by_endpoint"].get(endpoint, 0) + 1
    if "error" in result:
        _telemetry["errors"] += 1

    return result


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# DATA REST API — 14 endpoints
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

async def search_tokens(keyword: str, chain: str | None = None,
                        limit: int = 20) -> dict:
    """GET /v2/tokens — search tokens by keyword/symbol/address."""
    params: dict[str, Any] = {"keyword": keyword, "limit": limit}
    if chain:
        params["chain"] = chain
    return await _call(api_get, "/tokens", params)


async def search_details(token_ids: list[str]) -> dict:
    """POST /v2/tokens/search — batch token detail lookup (max 50).

    New in v2.4.0. token_ids format: ["address-chain", ...].
    """
    return await _call(api_post, "/tokens/search", {"token_ids": token_ids[:50]})


async def get_platform_tokens(platform: str, limit: int = 20) -> dict:
    """GET /v2/tokens/platform — launchpad/platform tokens."""
    return await _call(api_get, "/tokens/platform", {"tag": platform, "limit": limit})


async def get_token_detail(address: str, chain: str) -> dict:
    """GET /v2/tokens/{addr}-{chain} — full token detail."""
    return await _call(api_get, f"/tokens/{address}-{chain}")


async def get_batch_prices(token_ids: list[str]) -> dict:
    """POST /v2/tokens/price — batch prices (up to 200 tokens)."""
    evm_suffixes = ("-bsc", "-eth", "-base")
    normalized = [
        tid.lower() if tid.endswith(evm_suffixes) else tid
        for tid in token_ids
    ]
    return await _call(api_post, "/tokens/price", {"token_ids": normalized})


async def get_kline(address: str, chain: str,
                    interval: int = 60, size: int = 24) -> dict:
    """GET /v2/klines/token/{addr}-{chain} — OHLCV candles.

    Valid intervals (min): 1, 5, 15, 30, 60, 120, 240, 1440, 4320, 10080.
    """
    resp = await _call(api_get, f"/klines/token/{address}-{chain}",
                       {"interval": interval, "limit": size})
    if "error" not in resp:
        data = resp.get("data", {})
        points = data.get("points") if isinstance(data, dict) else None
        if isinstance(points, list) and len(points) > size:
            data["points"] = points[-size:]
    return resp


async def get_kline_pair(pair_address: str, chain: str,
                         interval: int = 60, size: int = 24) -> dict:
    """GET /v2/klines/pair/{pair}-{chain} — OHLCV candles by pair."""
    resp = await _call(api_get, f"/klines/pair/{pair_address}-{chain}",
                       {"interval": interval, "limit": size})
    if "error" not in resp:
        data = resp.get("data", {})
        points = data.get("points") if isinstance(data, dict) else None
        if isinstance(points, list) and len(points) > size:
            data["points"] = points[-size:]
    return resp


async def get_holders(address: str, chain: str) -> dict:
    """GET /v2/tokens/holders/{addr}-{chain} — top token holders.

    Changed in v2.4.0: path was /tokens/top100/, now /tokens/holders/.
    """
    return await _call(api_get, f"/tokens/holders/{address}-{chain}")


async def get_risk_report(address: str, chain: str) -> dict:
    """GET /v2/contracts/{addr}-{chain} — risk/honeypot report."""
    return await _call(api_get, f"/contracts/{address}-{chain}")


async def get_pair_txs(pair_address: str, chain: str) -> dict:
    """GET /v2/txs/{pair}-{chain} — recent swap transactions."""
    return await _call(api_get, f"/txs/{pair_address}-{chain}")


async def get_trending(chain: str, page_size: int = 20) -> dict:
    """GET /v2/tokens/trending — trending tokens on a chain."""
    return await _call(api_get, "/tokens/trending", {
        "chain": chain, "current_page": 0, "page_size": page_size,
    })


async def get_rank_topics() -> dict:
    """GET /v2/ranks/topics — available rank topic strings."""
    return await _call(api_get, "/ranks/topics")


async def get_ranks(topic: str) -> dict:
    """GET /v2/ranks — ranked tokens by topic."""
    return await _call(api_get, "/ranks", {"topic": topic})


async def get_supported_chains() -> dict:
    """GET /v2/supported_chains — all 130+ chain identifiers."""
    return await _call(api_get, "/supported_chains")


async def get_main_tokens(chain: str) -> dict:
    """GET /v2/tokens/main — main/native tokens for a chain."""
    return await _call(api_get, "/tokens/main", {"chain": chain})


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# TRADE — CHAIN WALLET API
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

async def get_quote(chain: str, in_amount: str, in_token: str,
                    out_token: str, swap_type: str) -> dict:
    """POST getAmountOut — swap quote (dry-run preview)."""
    payload = {
        "chain": chain, "inAmount": in_amount,
        "inTokenAddress": in_token, "outTokenAddress": out_token,
        "swapType": swap_type,
    }
    return await _call(trade_post, "/v1/thirdParty/chainWallet/getAmountOut", payload)


async def get_auto_slippage(chain: str, token: str,
                            use_mev: bool = False) -> dict:
    """POST getAutoSlippage — recommended slippage for a token.

    New in v2.4.0.
    """
    payload = {"chain": chain, "tokenAddress": token, "useMev": use_mev}
    return await _call(trade_post, "/v1/thirdParty/chainWallet/getAutoSlippage", payload)


async def get_gas_tip() -> dict:
    """GET getGasTip — current gas tip recommendation.

    New in v2.4.0.
    """
    return await _call(trade_get, "/v1/thirdParty/chainWallet/getGasTip")


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# TRADE — PROXY WALLET API
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

async def list_wallets(assets_ids: str | None = None) -> dict:
    """GET getUserByAssetsId — list proxy wallets."""
    params = {}
    if assets_ids:
        params["assetsIds"] = assets_ids
    return await _call(trade_get, "/v1/thirdParty/user/getUserByAssetsId",
                       params or None, True)


async def create_wallet(name: str) -> dict:
    """POST generateWallet — create delegate proxy wallet."""
    return await _call(trade_post, "/v1/thirdParty/user/generateWallet",
                       {"assetsName": name}, True)


async def market_order(chain: str, assets_id: str, in_token: str,
                       out_token: str, in_amount: str, swap_type: str,
                       slippage: str = "500", use_mev: bool = True,
                       auto_sell_config: list[dict] | None = None,
                       auto_gas: str | None = "average") -> dict:
    """POST sendSwapOrder — market order with optional auto-sell protection."""
    payload: dict[str, Any] = {
        "chain": chain, "assetsId": assets_id,
        "inTokenAddress": in_token, "outTokenAddress": out_token,
        "inAmount": in_amount, "swapType": swap_type,
        "slippage": slippage, "useMev": use_mev,
    }
    if auto_gas:
        payload["autoGas"] = auto_gas
    if auto_sell_config:
        payload["autoSellConfig"] = auto_sell_config
    return await _call(trade_post, "/v1/thirdParty/tx/sendSwapOrder",
                       payload, True)


async def get_swap_orders(chain: str, ids: str) -> dict:
    """GET getSwapOrder — query market order status."""
    return await _call(trade_get, "/v1/thirdParty/tx/getSwapOrder",
                       {"chain": chain, "ids": ids}, True)


async def get_limit_orders(chain: str, assets_id: str,
                           page_size: int = 20, page_no: int = 0,
                           status: str | None = None) -> dict:
    """GET getLimitOrder — query limit/auto-sell orders."""
    params: dict[str, Any] = {
        "chain": chain, "assetsId": assets_id,
        "pageSize": page_size, "pageNo": page_no,
    }
    if status:
        params["status"] = status
    return await _call(trade_get, "/v1/thirdParty/tx/getLimitOrder",
                       params, True)


async def cancel_limit_order(chain: str, ids: list[str]) -> dict:
    """POST cancelLimitOrder — cancel pending limit orders."""
    return await _call(trade_post, "/v1/thirdParty/tx/cancelLimitOrder",
                       {"chain": chain, "ids": ids}, True)


async def approve_token(chain: str, assets_id: str,
                        token_address: str) -> dict:
    """POST approve — EVM ERC-20 token approval (proxy wallet)."""
    return await _call(trade_post, "/v1/thirdParty/tx/approve", {
        "chain": chain, "assetsId": assets_id, "tokenAddress": token_address,
    }, True)


async def get_approval(chain: str, ids: str) -> dict:
    """GET getApprove — check approval status."""
    return await _call(trade_get, "/v1/thirdParty/tx/getApprove",
                       {"chain": chain, "ids": ids}, True)
