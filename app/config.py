from __future__ import annotations

"""ChainPulse configuration.

All settings in one place. Read from environment variables with safe defaults.
No secrets are stored in this file — only placeholder-safe defaults.
"""

import os

# ── AVE Cloud API credentials ─────────────────────────────
# Required: get keys at https://cloud.ave.ai/register
AVE_API_KEY: str = os.environ.get("AVE_API_KEY", "")
AVE_SECRET_KEY: str = os.environ.get("AVE_SECRET_KEY", "")
API_PLAN: str = os.environ.get("API_PLAN", "free")

# ── Scanner settings ──────────────────────────────────────
# Chains with full trading support (verified: ave.config ALL_CHAINS)
SCAN_CHAINS: list[str] = ["bsc", "solana"]

# Platform tags for launchpad discovery
# (verified: ave.constants VALID_PLATFORMS)
SCAN_PLATFORMS: list[str] = [
    "hot",
    "new",
    "meme",
    "pump_in_hot",       # Solana pump.fun — trending
    "pump_in_almost",    # Solana pump.fun — near graduation
    "fourmeme_in_hot",   # BSC fourmeme — trending
    "fourmeme_in_almost",# BSC fourmeme — near graduation
    "bonk_in_hot",       # Solana bonk — trending
]

# Rank topics for ranked discovery
# (verified: common topics from data-api-doc.md)
SCAN_TOPICS: list[str] = ["hot", "meme", "gainer", "new", "ai"]

# How often the scanner runs a full discovery cycle (seconds)
SCAN_INTERVAL_SECONDS: int = 120

# Max new candidates to analyze per scan cycle (controls rate limit usage)
MAX_CANDIDATES_PER_SCAN: int = 30

# Skip re-analyzing a token if analyzed within this window (seconds)
ANALYSIS_CACHE_TTL_SECONDS: int = 1800  # 30 minutes

# ── Analyzer safety thresholds (hard rejections) ──────────
# These are non-negotiable. A token failing any of these is REJECTED.
# Field sources verified from /v2/contracts/{addr}-{chain} response.
REJECT_IF_HONEYPOT: bool = True
REJECT_IF_RISK_CRITICAL: bool = True
REJECT_IF_TAX_ABOVE: float = 10.0        # percent (buy or sell)
REJECT_IF_TOP10_ABOVE: float = 60.0      # percent of total supply
REJECT_IF_TVL_BELOW: float = 5000.0      # USD

# ── Scoring weights (must sum to 100) ─────────────────────
SAFETY_MAX_POINTS: int = 30
HOLDER_MAX_POINTS: int = 20
MOMENTUM_MAX_POINTS: int = 25
LIQUIDITY_MAX_POINTS: int = 25

# Signal classification thresholds
THRESHOLD_STRONG_BUY: int = 75
THRESHOLD_BUY: int = 55
THRESHOLD_WATCH: int = 35

# ── Trading ───────────────────────────────────────────────
# Auto-trade must be explicitly enabled via environment
AUTO_TRADE_ENABLED: bool = os.environ.get("AUTO_TRADE_ENABLED", "false").lower() in ("true", "1", "yes")

# Minimum score to auto-trade (only STRONG_BUY)
AUTO_TRADE_MIN_SCORE: int = 75

# Proxy wallet ID (from create-wallet or list-wallets)
PROXY_WALLET_ASSETS_ID: str = os.environ.get("PROXY_WALLET_ASSETS_ID", "")

# Default buy amounts in smallest unit
# BSC: 0.0005 BNB = 500000000000000 wei (~$0.30)
# Solana: 0.002 SOL = 2000000 lamports (~$0.30)
DEFAULT_BUY_AMOUNT: dict[str, str] = {
    "bsc": "500000000000000",
    "eth": "500000000000000",
    "base": "500000000000000",
    "solana": "2000000",
}

# Native token addresses (verified: ave.config NATIVE_COIN)
NATIVE_TOKEN: dict[str, str] = {
    "bsc": "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
    "eth": "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
    "base": "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
    "solana": "sol",
}

# Max concurrent positions (risk management)
MAX_CONCURRENT_POSITIONS: int = 5

# Mandatory auto-sell rules applied to every trade
# (verified schema: trade-api-doc.md, AutoSellConfig fields)
# - Max 10 "default" rules + 1 "trailing" rule per order
# - priceChange: bps (5000 = +50%, -2500 = -25%)
# - sellRatio: bps (10000 = 100%, 5000 = 50%)
# - type: "default" (price target) or "trailing" (peak then drop)
AUTO_SELL_CONFIG: list[dict] = [
    {"priceChange": "-2500", "sellRatio": "10000", "type": "default"},   # stop-loss -25%
    {"priceChange": "5000",  "sellRatio": "5000",  "type": "default"},   # TP +50% sell half
    {"priceChange": "10000", "sellRatio": "5000",  "type": "default"},   # TP +100% sell rest
    {"priceChange": "1500",  "sellRatio": "10000", "type": "trailing"},  # trailing 15% drawdown
]

# ── Monitor ───────────────────────────────────────────────
PRICE_POLL_INTERVAL_SECONDS: int = 30

# ── Database ──────────────────────────────────────────────
DB_PATH: str = os.environ.get("DB_PATH", "data/chainpulse.db")

# ── Display ───────────────────────────────────────────────
# AVE Pro token link pattern (verified: operator-playbook.md)
AVE_PRO_LINK_TEMPLATE: str = "https://pro.ave.ai/token/{address}-{chain}"

# ── Demo Mode ─────────────────────────────────────────────
# When true, loads sample data from data/demo_signals.json
# instead of calling the AVE API. Allows judges to test without an API key.
DEMO_MODE: bool = os.environ.get("DEMO_MODE", "false").lower() in ("true", "1", "yes")

# Block explorer tx link patterns
EXPLORER_TX_LINK: dict[str, str] = {
    "bsc": "https://bscscan.com/tx/{tx_hash}",
    "eth": "https://etherscan.io/tx/{tx_hash}",
    "base": "https://basescan.org/tx/{tx_hash}",
    "solana": "https://solscan.io/tx/{tx_hash}",
}
