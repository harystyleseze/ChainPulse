from __future__ import annotations

"""Token analyzer with safety gate and composite scoring.

For each candidate token, calls 4 AVE endpoints:
  1. GET /v2/tokens/{addr}-{chain}         — token detail
  2. GET /v2/contracts/{addr}-{chain}      — risk/honeypot report
  3. GET /v2/tokens/top100/{addr}-{chain}  — holder concentration
  4. GET /v2/klines/token/{addr}-{chain}   — 24h price history (momentum)

Safety Gate (hard rejections):
  - honeypot == True → REJECTED
  - risk_level == "CRITICAL" → REJECTED
  - buy_tax > 10% or sell_tax > 10% → REJECTED
  - top 10 holders > 60% of supply → REJECTED
  - TVL < $5,000 → REJECTED

Scoring (0-100):
  - Safety:   0-30 pts (risk_level, tax, ownership)
  - Holders:  0-20 pts (top10 concentration, holder count)
  - Momentum: 0-25 pts (price changes, volume, kline trend)
  - Liquidity:0-25 pts (TVL, TVL/MCap ratio)

Classification:
  - 75-100: STRONG_BUY
  - 55-74:  BUY
  - 35-54:  WATCH
  - 0-34:   SKIP
  - Failed safety: REJECTED
"""

import logging
from typing import Any

from app import config, db
from app import ave_client

logger = logging.getLogger(__name__)


# ── Safety Gate ────────────────────────────────────────────

def _safe_float(value: Any, default: float = 0.0) -> float:
    """Safely convert a value to float."""
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _extract_data_dict(response: dict) -> dict:
    """Safely extract the 'data' dict from an API response.

    Handles these shapes:
    - {"data": {...}}            → returns the dict
    - {"data": [{...}, ...]}     → returns the first dict in the list
    - {"data": "not found"}      → returns {}
    - {"error": "..."}           → returns {}
    """
    if "error" in response:
        return {}
    data = response.get("data")
    if isinstance(data, dict):
        return data
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0]
    return {}


def _extract_market_data(token_data: dict) -> dict:
    """Extract market data from token detail response.

    The /v2/tokens/{addr}-{chain} endpoint returns most data inside pairs[].
    This function normalizes it to a flat dict with consistent field names.

    Verified from live API response for WBNB:
    - pairs[0].token1_price_usd, market_cap, volume_u, price_change_24h
    - Top-level: only 'is_audited' and 'pairs' exist
    """
    td = _extract_data_dict(token_data)
    result = {
        "price": 0, "mcap": 0, "tvl": 0, "volume_24h": 0,
        "price_change_24h": 0, "price_change_1h": 0,
        "symbol": "", "name": "",
    }

    # Try top-level fields first (some endpoints include them)
    for field in ("price", "current_price_usd", "price_usd"):
        v = _safe_float(td.get(field))
        if v > 0:
            result["price"] = v
            break

    for field in ("market_cap", "mcap", "fdv"):
        v = _safe_float(td.get(field))
        if v > 0:
            result["mcap"] = v
            break

    for field in ("tvl", "main_pair_tvl"):
        v = _safe_float(td.get(field))
        if v > 0:
            result["tvl"] = v
            break

    for field in ("tx_volume_u_24h", "volume_24h", "token_tx_volume_usd_24h"):
        v = _safe_float(td.get(field))
        if v > 0:
            result["volume_24h"] = v
            break

    for field in ("price_change_24h", "token_price_change_24h"):
        v = _safe_float(td.get(field))
        if v != 0:
            result["price_change_24h"] = v
            break

    for field in ("price_change_1h", "token_price_change_1h"):
        v = _safe_float(td.get(field))
        if v != 0:
            result["price_change_1h"] = v
            break

    result["symbol"] = td.get("symbol", "") or td.get("token_symbol", "") or ""
    result["name"] = td.get("name", "") or td.get("token_name", "") or ""

    # Fall back to pairs[0] data if top-level is empty
    pairs = td.get("pairs", [])
    if isinstance(pairs, list) and pairs and isinstance(pairs[0], dict):
        p = pairs[0]
        target = p.get("target_token", "")
        # Determine which token in the pair is ours
        if p.get("token0_address", "").lower() == target.lower():
            price_field = "token0_price_usd"
        else:
            price_field = "token1_price_usd"

        if result["price"] == 0:
            result["price"] = _safe_float(p.get(price_field))
        if result["mcap"] == 0:
            result["mcap"] = _safe_float(p.get("market_cap") or p.get("fdv"))
        if result["volume_24h"] == 0:
            result["volume_24h"] = _safe_float(p.get("volume_u"))
        if result["price_change_24h"] == 0:
            result["price_change_24h"] = _safe_float(p.get("price_change_24h") or p.get("price_change"))
        if result["price_change_1h"] == 0:
            result["price_change_1h"] = _safe_float(p.get("price_change_1h"))
        if result["tvl"] == 0:
            # Estimate TVL from pair reserves
            r0 = _safe_float(p.get("reserve0"))
            r1 = _safe_float(p.get("reserve1"))
            p0 = _safe_float(p.get("token0_price_usd"))
            p1 = _safe_float(p.get("token1_price_usd"))
            tvl_est = r0 * p0 + r1 * p1
            if tvl_est > 0:
                result["tvl"] = tvl_est

    return result


def check_safety(risk_data: dict, holder_data: dict,
                 token_data: dict) -> tuple[bool, str, dict]:
    """Run the safety gate. Returns (passed, rejection_reason, details).

    All field names verified against AVE API response schemas.
    """
    details: dict[str, Any] = {
        "risk_level": "UNKNOWN",
        "honeypot": False,
        "buy_tax": 0.0,
        "sell_tax": 0.0,
        "ownership_renounced": False,
        "top10_concentration": 0.0,
        "holder_count": 0,
        "tvl": 0.0,
    }

    # ── Extract risk fields ──
    risk = _extract_data_dict(risk_data)
    if isinstance(risk, dict):
        details["risk_level"] = risk.get("risk_level", "UNKNOWN") or "UNKNOWN"
        details["honeypot"] = bool(risk.get("honeypot", False))
        details["buy_tax"] = _safe_float(risk.get("buy_tax"))
        details["sell_tax"] = _safe_float(risk.get("sell_tax"))
        details["ownership_renounced"] = bool(risk.get("ownership_renounced", False))

    # ── Extract holder fields ──
    holders_list = holder_data.get("data", []) if "error" not in holder_data else []
    # Handle case where data is a dict wrapping the list
    if isinstance(holders_list, dict):
        holders_list = holders_list.get("holders", holders_list.get("data", []))
    if isinstance(holders_list, dict):
        # Some responses wrap in a dict with a 'holders' key
        holders_list = holders_list.get("holders", [])
    if not isinstance(holders_list, list):
        holders_list = []

    details["holder_count"] = len(holders_list)

    if holders_list:
        sorted_holders = sorted(
            holders_list,
            key=lambda h: _safe_float(h.get("percentage")),
            reverse=True,
        )
        details["top10_concentration"] = sum(
            _safe_float(h.get("percentage"))
            for h in sorted_holders[:10]
        )
    else:
        # Empty holder data = assume worst case (PROD quirk: some tokens return empty)
        details["top10_concentration"] = 100.0

    # ── Extract TVL from token detail ──
    token_info = _extract_data_dict(token_data)
    details["tvl"] = _safe_float(token_info.get("tvl"))

    # ── Apply rejection rules ──
    if config.REJECT_IF_HONEYPOT and details["honeypot"]:
        return False, "HONEYPOT DETECTED", details

    if config.REJECT_IF_RISK_CRITICAL and details["risk_level"] == "CRITICAL":
        return False, "CRITICAL risk level", details

    if details["buy_tax"] > config.REJECT_IF_TAX_ABOVE:
        return False, f"Buy tax too high: {details['buy_tax']:.1f}%", details

    if details["sell_tax"] > config.REJECT_IF_TAX_ABOVE:
        return False, f"Sell tax too high: {details['sell_tax']:.1f}%", details

    if details["top10_concentration"] > config.REJECT_IF_TOP10_ABOVE:
        return False, (
            f"Top 10 holders own {details['top10_concentration']:.1f}% "
            f"(threshold: {config.REJECT_IF_TOP10_ABOVE}%)"
        ), details

    if details["tvl"] < config.REJECT_IF_TVL_BELOW:
        return False, (
            f"TVL too low: ${details['tvl']:,.0f} "
            f"(minimum: ${config.REJECT_IF_TVL_BELOW:,.0f})"
        ), details

    return True, "", details


# ── Scoring ────────────────────────────────────────────────

def compute_score(safety_details: dict, market: dict,
                  kline_data: dict) -> tuple[int, list[str]]:
    """Compute composite alpha score (0-100).

    Args:
        safety_details: from check_safety()
        market: from _extract_market_data() — normalized price/mcap/tvl/volume/changes
        kline_data: raw kline API response

    Returns (score, reasons_list).
    """
    score = 0
    reasons: list[str] = []

    # ── Safety score (0-30) ──
    risk_level = safety_details.get("risk_level", "UNKNOWN")
    risk_pts_map = {"LOW": 30, "MEDIUM": 20, "HIGH": 5, "CRITICAL": 0, "UNKNOWN": 10}
    safety_pts = risk_pts_map.get(risk_level, 10)

    total_tax = safety_details.get("buy_tax", 0) + safety_details.get("sell_tax", 0)
    if total_tax > 10:
        safety_pts = max(safety_pts - 15, 0)

    if safety_details.get("ownership_renounced"):
        safety_pts = min(safety_pts + 5, config.SAFETY_MAX_POINTS)

    safety_pts = max(0, min(safety_pts, config.SAFETY_MAX_POINTS))
    score += safety_pts
    reasons.append(f"Safety: {risk_level} ({safety_pts}pts)")

    # ── Holder score (0-20) ──
    top10 = safety_details.get("top10_concentration", 100)
    holder_count = safety_details.get("holder_count", 0)

    if top10 < 30:
        holder_pts = 20
    elif top10 < 50:
        holder_pts = 10
    else:
        holder_pts = 0

    if holder_count > 500:
        holder_pts = min(holder_pts + 5, config.HOLDER_MAX_POINTS + 5)

    holder_pts = min(holder_pts, config.HOLDER_MAX_POINTS)
    score += holder_pts
    reasons.append(f"Holders: top10={top10:.1f}%, count={holder_count} ({holder_pts}pts)")

    # ── Momentum score (0-25) ──
    # Use extracted market data (reads from pairs[] correctly)
    price_change_24h = market.get("price_change_24h", 0)
    price_change_1h = market.get("price_change_1h", 0)
    volume_24h = market.get("volume_24h", 0)

    momentum_pts = 0
    if price_change_24h > 0:
        momentum_pts += 5
    if price_change_1h > 0:
        momentum_pts += 5
    if volume_24h > 50000:
        momentum_pts += 5

    # Kline trend: count consecutive up-candles in last 6
    consecutive_up = _count_consecutive_up_candles(kline_data)
    if consecutive_up >= 3:
        momentum_pts += 10

    momentum_pts = min(momentum_pts, config.MOMENTUM_MAX_POINTS)
    score += momentum_pts
    reasons.append(
        f"Momentum: 24h={price_change_24h:+.1f}%, vol=${volume_24h:,.0f} ({momentum_pts}pts)"
    )

    # ── Liquidity score (0-25) ──
    tvl = market.get("tvl", 0) or safety_details.get("tvl", 0)
    mcap = market.get("mcap", 0)

    if tvl > 50000:
        liq_pts = 20
    elif tvl > 10000:
        liq_pts = 10
    else:
        liq_pts = 0

    if mcap > 0 and tvl / mcap > 0.05:
        liq_pts = min(liq_pts + 5, config.LIQUIDITY_MAX_POINTS)

    liq_pts = min(liq_pts, config.LIQUIDITY_MAX_POINTS)
    score += liq_pts
    reasons.append(f"Liquidity: TVL=${tvl:,.0f}, MCap=${mcap:,.0f} ({liq_pts}pts)")

    return score, reasons


def _count_consecutive_up_candles(kline_data: dict) -> int:
    """Count consecutive candles with close > open in the last 6 candles."""
    if "error" in kline_data:
        return 0
    data = kline_data.get("data", {})
    points = data.get("points", []) if isinstance(data, dict) else []
    if not isinstance(points, list) or not points:
        return 0

    # Take last 6 candles
    recent = points[-6:]
    count = 0
    for candle in reversed(recent):
        if not isinstance(candle, dict):
            break
        o = _safe_float(candle.get("open"))
        c = _safe_float(candle.get("close"))
        if o > 0 and c > o:
            count += 1
        else:
            break
    return count


def classify(score: int, safety_passed: bool) -> str:
    """Map score to signal level."""
    if not safety_passed:
        return "REJECTED"
    if score >= config.THRESHOLD_STRONG_BUY:
        return "STRONG_BUY"
    if score >= config.THRESHOLD_BUY:
        return "BUY"
    if score >= config.THRESHOLD_WATCH:
        return "WATCH"
    return "SKIP"


# ── Main analyze function ─────────────────────────────────

async def analyze_and_store(address: str, chain: str,
                            symbol: str = "", name: str = "") -> dict[str, Any]:
    """Full analysis pipeline: fetch data → safety gate → score → store.

    Calls 4 AVE endpoints:
      - get_token_detail
      - get_risk_report
      - get_holders
      - get_kline
    """
    logger.info("Analyzing %s (%s) on %s", symbol or address[:12], name, chain)

    # Fetch all data (sequential to respect rate limits)
    token_data = await ave_client.get_token_detail(address, chain)
    risk_data = await ave_client.get_risk_report(address, chain)
    holder_data = await ave_client.get_holders(address, chain)
    kline_data = await ave_client.get_kline(address, chain, interval=60, size=24)

    # Extract market data from token detail (handles pairs[] nesting)
    mkt = _extract_market_data(token_data)
    if not symbol:
        symbol = mkt["symbol"] or address[:8]
    if not name:
        name = mkt["name"] or ""

    # Inject TVL from market data into token_data for safety gate
    # (safety gate reads TVL from token_data)
    td = _extract_data_dict(token_data)
    if not td.get("tvl") and mkt["tvl"] > 0:
        if isinstance(token_data.get("data"), dict):
            token_data["data"]["tvl"] = mkt["tvl"]

    # Safety gate
    safety_passed, rejection_reason, safety_details = check_safety(
        risk_data, holder_data, token_data
    )

    # Override safety_details TVL with extracted market data
    if safety_details["tvl"] == 0 and mkt["tvl"] > 0:
        safety_details["tvl"] = mkt["tvl"]
        # Re-check TVL rejection with corrected value
        if rejection_reason and "TVL too low" in rejection_reason and mkt["tvl"] >= config.REJECT_IF_TVL_BELOW:
            safety_passed = True
            rejection_reason = ""

    # Compute score (even for rejected tokens, for informational display)
    # Pass extracted market data (not raw token_data) so momentum/liquidity
    # reads from the correct fields (pairs[] nesting handled by _extract_market_data)
    score, reasons = compute_score(safety_details, mkt, kline_data)

    # Classify
    level = classify(score, safety_passed)

    if not safety_passed:
        score = 0
        reasons.insert(0, f"REJECTED: {rejection_reason}")

    # Use extracted market data
    price_usd = mkt["price"]
    price_change_24h = mkt["price_change_24h"]
    mcap = mkt["mcap"]
    volume_24h = mkt["volume_24h"]

    # Store signal
    signal_id = await db.insert_signal(
        address=address,
        chain=chain,
        symbol=symbol,
        name=name,
        score=score,
        level=level,
        risk_level=safety_details.get("risk_level", "UNKNOWN"),
        honeypot=safety_details.get("honeypot", False),
        buy_tax=safety_details.get("buy_tax", 0),
        sell_tax=safety_details.get("sell_tax", 0),
        top10_concentration=safety_details.get("top10_concentration", 0),
        holder_count=safety_details.get("holder_count", 0),
        tvl=safety_details.get("tvl", 0),
        mcap=mcap,
        volume_24h=volume_24h,
        price_usd=price_usd,
        price_change_24h=price_change_24h,
        reasons=reasons,
        rejection_reason=rejection_reason,
    )

    logger.info(
        "%s %s (%s) on %s: score=%d level=%s%s",
        symbol, address[:12], name, chain, score, level,
        f" — {rejection_reason}" if rejection_reason else "",
    )

    return {
        "signal_id": signal_id,
        "address": address,
        "chain": chain,
        "symbol": symbol,
        "name": name,
        "score": score,
        "level": level,
        "reasons": reasons,
        "rejection_reason": rejection_reason,
        "safety": safety_details,
        "price_usd": price_usd,
    }


async def analyze_single(address: str, chain: str) -> dict[str, Any]:
    """On-demand analysis of a single token (called from the API)."""
    return await analyze_and_store(address, chain)
