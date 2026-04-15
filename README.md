# ChainPulse

**Multi-Chain DeFi Intelligence + Protected Auto-Trading**

Built for the [AVE Claw Hackathon 2026](https://clawhackathon.aveai.trade/) | Powered by [AVE Cloud Skills](https://cloud.ave.ai/)

---

## The Problem

Every day, thousands of tokens launch across DeFi. Over 90% are scams — honeypots, rug pulls, and tax traps. Traders who want to catch real opportunities face three challenges:

1. **Discovery is fragmented** — manually checking trending lists, launchpads, and social media across chains
2. **Safety analysis is manual** — separately verifying contract risk, holder concentration, and liquidity before buying
3. **Trading is unprotected** — most traders don't set stop-losses and get wiped by sudden dumps

## The Solution

ChainPulse automates the entire pipeline: **Discover → Analyze → Protect → Trade** — using 22 AVE Cloud API endpoints across all 4 Skills.

| Step | What ChainPulse Does | AVE Skills Used |
|------|---------------------|-----------------|
| **Discover** | Scans trending tokens, 8+ launchpads (pump.fun, fourmeme, bonk), and ranked topics across BSC and Solana | ave-data-rest |
| **Analyze** | Deep safety check: honeypot detection, tax analysis, holder concentration, risk scoring, momentum calculation | ave-data-rest |
| **Score** | Composite 0-100 alpha score combining safety (30pts), holders (20pts), momentum (25pts), liquidity (25pts) | ave-data-rest |
| **Protect** | Every trade gets mandatory auto-sell: -25% stop-loss, +50%/+100% take-profit, 15% trailing stop | ave-trade-proxy-wallet |
| **Trade** | Protected market orders via proxy wallet with server-side auto-sell execution | ave-trade-proxy-wallet, ave-trade-chain-wallet |
| **Monitor** | Live P&L tracking with batch price polling and real-time dashboard updates | ave-data-rest |

---

## Architecture

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                            ChainPulse Architecture                          │
│                                                                             │
│  ┌───────────────────── DISCOVERY LAYER ──────────────────────┐             │
│  │                                                            │             │
│  │   Scanner (runs every 120s)                                │             │
│  │   │                                                        │             │
│  │   ├── GET /v2/tokens/trending      ← BSC, Solana          │             │
│  │   ├── GET /v2/tokens/platform      ← pump.fun, fourmeme,  │             │
│  │   │                                  bonk, meteora...      │             │
│  │   ├── GET /v2/ranks?topic=         ← hot, meme, gainer,   │             │
│  │   │                                  new, ai               │             │
│  │   ├── GET /v2/tokens?keyword=      ← watchlist search      │             │
│  │   ├── GET /v2/ranks/topics         ← available topics      │             │
│  │   └── GET /v2/tokens/main          ← native token refs     │             │
│  │                                                            │             │
│  │   Output: Deduplicated list of (address, chain) candidates │             │
│  └────────────────────────┬───────────────────────────────────┘             │
│                           │                                                 │
│                           ▼                                                 │
│  ┌───────────────────── ANALYSIS LAYER ───────────────────────┐             │
│  │                                                            │             │
│  │   Analyzer (per token, 4 API calls)                        │             │
│  │   │                                                        │             │
│  │   ├── GET /v2/tokens/{addr}-{chain}                        │             │
│  │   │   └── price, MCap, TVL, volume, price changes          │             │
│  │   │                                                        │             │
│  │   ├── GET /v2/contracts/{addr}-{chain}                     │             │
│  │   │   └── risk_level, honeypot, buy_tax, sell_tax,         │             │
│  │   │       ownership_renounced                              │             │
│  │   │                                                        │             │
│  │   ├── GET /v2/tokens/holders/{addr}-{chain}                 │             │
│  │   │   └── holder addresses, balances, concentration %      │             │
│  │   │                                                        │             │
│  │   └── GET /v2/klines/token/{addr}-{chain}                  │             │
│  │       └── 24 x 1h candles for momentum calculation         │             │
│  │                                                            │             │
│  └────────────────────────┬───────────────────────────────────┘             │
│                           │                                                 │
│                           ▼                                                 │
│  ┌─── SAFETY GATE ────────────────────────────────────────────┐             │
│  │                                                            │             │
│  │   REJECT if ANY of:                                        │             │
│  │   ├── honeypot = true                                      │             │
│  │   ├── risk_level = CRITICAL                                │             │
│  │   ├── buy_tax > 10% OR sell_tax > 10%                      │             │
│  │   ├── top 10 holders > 60% of supply                       │             │
│  │   └── TVL < $5,000                                         │             │
│  │                                                            │             │
│  │   PASS ──► Composite Score (0-100)                         │             │
│  │            ├── Safety:   0-30pts (risk, tax, ownership)    │             │
│  │            ├── Holders:  0-20pts (concentration, count)    │             │
│  │            ├── Momentum: 0-25pts (price change, volume)    │             │
│  │            └── Liquidity:0-25pts (TVL, TVL/MCap ratio)     │             │
│  │                                                            │             │
│  │   Classification:                                          │             │
│  │   ├── 75-100: STRONG_BUY (green)                           │             │
│  │   ├── 55-74:  BUY (blue)                                   │             │
│  │   ├── 35-54:  WATCH (gray)                                 │             │
│  │   └── 0-34:   SKIP                                         │             │
│  │                                                            │             │
│  └────────────────────────┬───────────────────────────────────┘             │
│                           │                                                 │
│              ┌────────────┴────────────┐                                    │
│              ▼                         ▼                                    │
│  ┌─── SIGNAL STORED ──┐   ┌─── AUTO-TRADE (if enabled) ──────┐             │
│  │                     │   │                                  │             │
│  │  → SQLite DB        │   │  Only if STRONG_BUY (≥75)        │             │
│  │  → SSE broadcast    │   │                                  │             │
│  │  → Dashboard card   │   │  1. POST getAmountOut (quote)    │             │
│  │                     │   │  2. POST sendSwapOrder            │             │
│  └─────────────────────┘   │     + autoSellConfig:             │             │
│                            │     ├── -25% stop-loss            │             │
│                            │     ├── +50% TP (sell half)       │             │
│                            │     ├── +100% TP (sell rest)      │             │
│                            │     └── 15% trailing stop         │             │
│                            │  3. GET getSwapOrder (confirm)    │             │
│                            │  4. → Position created in DB      │             │
│                            └──────────────┬───────────────────┘             │
│                                           │                                 │
│                                           ▼                                 │
│  ┌───────────────────── MONITOR LAYER ────────────────────────┐             │
│  │                                                            │             │
│  │   Price Monitor (runs every 30s)                           │             │
│  │   │                                                        │             │
│  │   ├── POST /v2/tokens/price  ← batch up to 200 tokens     │             │
│  │   ├── Update current_price for each position               │             │
│  │   ├── Calculate unrealized P&L                             │             │
│  │   └── SSE broadcast → Dashboard live update                │             │
│  │                                                            │             │
│  └────────────────────────────────────────────────────────────┘             │
│                                                                             │
│  ┌───────────────────── PRESENTATION LAYER ───────────────────┐             │
│  │                                                            │             │
│  │   FastAPI Backend (9 routes)                               │             │
│  │   ├── GET  /api/signals     ← scored token feed            │             │
│  │   ├── GET  /api/positions   ← active positions + P&L       │             │
│  │   ├── GET  /api/trades      ← trade history                │             │
│  │   ├── GET  /api/status      ← system health                │             │
│  │   ├── GET  /api/token/:a/:c ← on-demand analysis           │             │
│  │   ├── POST /api/trade       ← manual trade trigger          │             │
│  │   └── GET  /api/events      ← SSE real-time stream          │             │
│  │                                                            │             │
│  │   Single-Page Dashboard (static/index.html)                │             │
│  │   ├── Signal feed (color-coded cards)                      │             │
│  │   ├── Token detail modal (full analysis breakdown)         │             │
│  │   ├── Active positions (live P&L via SSE)                  │             │
│  │   ├── Trade history (tx hashes → block explorer)           │             │
│  │   └── System status panel                                  │             │
│  │                                                            │             │
│  └────────────────────────────────────────────────────────────┘             │
└─────────────────────────────────────────────────────────────────────────────┘
```

### Data Flow Summary

```
AVE Cloud API ← (22 endpoints) ← ave_client.py
    │
    ├── scanner.py    → discovers tokens       → db.py (signals table)
    ├── analyzer.py   → scores + gates tokens  → db.py (signals table)
    ├── trader.py     → executes trades        → db.py (trades + positions tables)
    └── monitor.py    → polls live prices      → db.py (positions table)
                                                    │
                                                    ▼
                                              main.py (FastAPI)
                                                    │
                                                    ▼
                                              index.html (SSE)
```

---

## AVE Cloud Skills Integration (22 endpoints)

### Skill 1: ave-data-rest (13 endpoints)

| # | Endpoint | Used By | Purpose |
|---|----------|---------|---------|
| 1 | `GET /v2/tokens/trending` | Scanner | Trending tokens per chain |
| 2 | `GET /v2/tokens/platform` | Scanner | Launchpad tokens (pump.fun, fourmeme, bonk...) |
| 3 | `GET /v2/ranks` | Scanner | Ranked tokens by topic |
| 4 | `GET /v2/tokens?keyword=` | Scanner | Watchlist token search |
| 5 | `GET /v2/tokens/main` | Scanner | Native token references |
| 6 | `GET /v2/ranks/topics` | Scanner | Available rank topics |
| 7 | `GET /v2/tokens/{addr}-{chain}` | Analyzer | Full token detail |
| 8 | `GET /v2/contracts/{addr}-{chain}` | Analyzer | Risk/honeypot report |
| 9 | `GET /v2/tokens/holders/{addr}-{chain}` | Analyzer | Holder concentration |
| 10 | `GET /v2/klines/token/{addr}-{chain}` | Analyzer | 24h price history |
| 11 | `POST /v2/tokens/price` | Monitor | Batch live prices (up to 200) |
| 12 | `GET /v2/txs/{pair}-{chain}` | Analyzer | Swap transaction analysis |
| 13 | `GET /v2/supported_chains` | Status | Chain validation |

### Skill 2: ave-trade-chain-wallet (1 endpoint)

| # | Endpoint | Used By | Purpose |
|---|----------|---------|---------|
| 14 | `POST getAmountOut` | Trader | Swap quote (dry-run preview) |

### Skill 3: ave-trade-proxy-wallet (8 endpoints)

| # | Endpoint | Used By | Purpose |
|---|----------|---------|---------|
| 15 | `GET getUserByAssetsId` | Trader | List proxy wallets |
| 16 | `POST generateWallet` | Setup | Create proxy wallet |
| 17 | `POST sendSwapOrder` | Trader | Market order + auto-sell |
| 18 | `GET getSwapOrder` | Trader | Order confirmation |
| 19 | `GET getLimitOrder` | Trader | Auto-sell order status |
| 20 | `POST cancelLimitOrder` | Trader | Cancel stale orders |
| 21 | `POST approve` | Trader | EVM token approval |
| 22 | `GET getApprove` | Trader | Approval status |

### Skill 4: ave-data-wss (used if API_PLAN=pro)

WebSocket streams for real-time price monitoring and order status push (`watch-price`, `watch-orders`).

---

## Quick Start

See **[QUICKSTART.md](QUICKSTART.md)** for a detailed step-by-step guide.

### 30-Second Setup (scanning + analysis only)

```bash
git clone <repo-url> && cd chainpulse
cp .env.example .env
# Edit .env → set AVE_API_KEY (get free key at https://cloud.ave.ai/register)
python3 -m pip install -r requirements.txt
./run.sh
# Open http://localhost:8000
```

### Docker

```bash
cp .env.example .env   # Edit with your keys
docker compose up --build
# Open http://localhost:8000
```

---

## Safety Checks

Every token must pass **all** of these before it can be scored or traded:

| Check | API Source | Rejection Rule |
|-------|-----------|----------------|
| Honeypot | `GET /v2/contracts/{addr}-{chain}` | `honeypot = true` |
| Risk Level | `GET /v2/contracts/{addr}-{chain}` | `risk_level = "CRITICAL"` |
| Buy Tax | `GET /v2/contracts/{addr}-{chain}` | `> 10%` |
| Sell Tax | `GET /v2/contracts/{addr}-{chain}` | `> 10%` |
| Holder Concentration | `GET /v2/tokens/holders/{addr}-{chain}` | Top 10 holders > 60% |
| Liquidity | `GET /v2/tokens/{addr}-{chain}` | TVL < $5,000 |

Tokens that fail any check are labeled **REJECTED** and displayed in red. No trade can be executed for rejected tokens.

## Auto-Sell Protection

Every trade has **mandatory, non-removable** protection rules:

| Rule | Trigger | Action |
|------|---------|--------|
| Stop-Loss | Price drops 25% from entry | Sell 100% of position |
| Take-Profit 1 | Price rises 50% from entry | Sell 50% of position |
| Take-Profit 2 | Price rises 100% from entry | Sell remaining 50% |
| Trailing Stop | Price drops 15% from peak | Sell 100% of position |

These are executed **server-side by AVE** via the `autoSellConfig` parameter on `sendSwapOrder` — not dependent on ChainPulse being online.

---

## Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `AVE_API_KEY` | *(required)* | AVE Cloud API key |
| `AVE_SECRET_KEY` | *(required for trading)* | HMAC signing secret |
| `API_PLAN` | `free` | `free` / `normal` / `pro` |
| `AUTO_TRADE_ENABLED` | `false` | Enable automatic trading |
| `PROXY_WALLET_ASSETS_ID` | *(empty)* | Proxy wallet ID for trading |
| `DEMO_MODE` | `false` | Load sample data without API key |
| `AVE_IN_SERVER` | `true` | Use async httpx path (recommended) |
| `DB_PATH` | `data/chainpulse.db` | SQLite database location |

### API Plan Capabilities

| Feature | free | normal | pro |
|---------|------|--------|-----|
| Token scanning | 1 req/s | 5 req/s | 20 req/s |
| Safety analysis | 1 req/s | 5 req/s | 20 req/s |
| Proxy wallet trading | No | Yes | Yes |
| WebSocket streams | No | No | Yes |

---

## Tech Stack

| Component | Technology | Why |
|-----------|-----------|-----|
| Backend | Python 3.9+ / FastAPI | Same language as AVE SDK; async; auto-docs |
| Frontend | Single HTML / Tailwind CDN | Zero build tools; ships in one file |
| Database | SQLite / aiosqlite | Zero config; sufficient for demo |
| Real-time | SSE + WebSocket (WSS) | SSE for dashboard, WSS for price/order streams |
| AVE Integration | Native async import (httpx) | Direct import from ave.http; built-in rate limiter |
| Deployment | Docker Compose | One command: `docker compose up` |

## Project Structure

```
chainpulse/
├── app/
│   ├── main.py          # FastAPI: 9 routes, SSE, background tasks
│   ├── config.py        # All settings, thresholds, auto-sell rules
│   ├── ave_client.py    # 22+ AVE endpoints via native async import (ave.http)
│   ├── db.py            # SQLite: signals, trades, positions + outcome tracking
│   ├── scanner.py       # Token discovery (trending, platforms, ranks) + demo mode
│   ├── analyzer.py      # Safety gate + composite scoring (0-100)
│   ├── trader.py        # Protected proxy wallet trading
│   ├── monitor.py       # Price polling + signal outcome tracking for P&L
│   └── wss_client.py    # WebSocket: real-time price + order status streams
├── static/
│   └── index.html       # Single-file dashboard (dark theme, SSE, glow effects)
├── data/
│   └── demo_signals.json # Sample data for demo mode (no API key needed)
├── ave-cloud-skill/     # AVE Cloud SDK v2.4.0
├── requirements.txt     # 7 dependencies (httpx, websockets, fastapi, etc.)
├── Dockerfile
├── docker-compose.yml
├── run.sh               # One-command launcher
├── QUICKSTART.md        # Detailed setup guide
└── .env.example
```

## REST API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/` | Dashboard |
| GET | `/api/signals` | Recent signals (scored tokens) |
| GET | `/api/positions` | Active positions with live P&L |
| GET | `/api/trades` | Trade history |
| GET | `/api/status` | System health, telemetry, configuration |
| GET | `/api/token/{address}/{chain}` | On-demand token analysis |
| POST | `/api/quote` | Swap quote preview (dry-run) |
| POST | `/api/trade` | Execute a protected trade |
| GET | `/api/events` | SSE stream for real-time updates |

## Demo Mode

Run without an AVE API key using pre-loaded sample data:

```bash
DEMO_MODE=true python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

This loads 12 sample signals (2 STRONG_BUY, 3 BUY, 3 WATCH, 4 REJECTED) from `data/demo_signals.json`. The dashboard works identically — judges can test the full UI without API credentials.

## License

MIT
