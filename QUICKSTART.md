# ChainPulse — Quick Start Guide

Step-by-step guide to get ChainPulse running from scratch.

---

## Quick Demo (No API Key Needed)

If you just want to see ChainPulse working immediately:

```bash
git clone <repo-url> && cd chainpulse
python3 -m pip install -r requirements.txt
DEMO_MODE=true AVE_IN_SERVER=true AVE_USE_DOCKER=false python3 -m uvicorn app.main:app --port 8000
```

Open http://localhost:8000 — 12 sample signals load instantly (2 STRONG_BUY, 3 BUY, 3 WATCH, 4 REJECTED). No API key required.

For live data from the real AVE Cloud API, continue below.

---

## Step 1: Get AVE Cloud API Keys

1. Go to https://cloud.ave.ai/register
2. Create an account
3. From the dashboard, copy your **API Key**
4. Note your plan level:
   - **free** — scanning + analysis works (1 request/second)
   - **normal** — adds proxy wallet trading (5 req/s)
   - **pro** — adds WebSocket streams (20 req/s)

If you want to demo trading, you need `normal` or `pro`. For scanning and analysis only, `free` works.

If you have a `normal` or `pro` plan and want to trade, also copy your **Secret Key** (needed for proxy wallet HMAC signatures).

---

## Step 2: Clone and Configure

```bash
# Clone the repository
git clone <repo-url>
cd chainpulse

# Create your environment file from the template
cp .env.example .env
```

Edit `.env` with your favorite editor:

```bash
# .env — fill in your real values
AVE_API_KEY=paste_your_api_key_here
AVE_SECRET_KEY=paste_your_secret_key_here
API_PLAN=normal
```

**Leave `AUTO_TRADE_ENABLED=false` for now.** You can enable it after verifying everything works.

---

## Step 3: Install Dependencies

### Option A: Direct (recommended for development)

```bash
python3 -m pip install -r requirements.txt
```

Requires Python 3.9+. Check with `python3 --version`.

### Option B: Docker

```bash
docker compose build
```

---

## Step 4: Start ChainPulse

### Option A: Direct

```bash
chmod +x run.sh
./run.sh
```

Or manually:

```bash
# Load environment
export $(grep -v '^#' .env | xargs)
export AVE_USE_DOCKER=false
mkdir -p data

# Start
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### Option B: Docker

```bash
docker compose up
```

---

## Step 5: Open the Dashboard

Open http://localhost:8000 in your browser.

You should see:
- **Header**: "ChainPulse" with a status indicator (yellow = connecting, green = live)
- **Signal Feed**: Empty initially, with "Waiting for scanner..." message
- **System Panel**: Shows your plan, chains being scanned, and safety thresholds

Within **~2 minutes**, the scanner will complete its first cycle and signals will start appearing:

- **Green cards** = STRONG_BUY (score 75-100)
- **Blue cards** = BUY (score 55-74)
- **Gray cards** = WATCH (score 35-54)
- **Red cards** = REJECTED (failed safety gate)

Click any card to see the full analysis: score breakdown, risk details, holder concentration, and an AVE Pro link.

---

## Step 6: Analyze a Specific Token (Optional)

You can analyze any token on-demand without waiting for the scanner:

```
GET http://localhost:8000/api/token/{address}/{chain}
```

Example — analyze WBNB on BSC:
```
http://localhost:8000/api/token/0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c/bsc
```

This calls 4 AVE endpoints (token detail, risk, holders, kline) and returns a full analysis with score.

---

## Step 7: Enable Trading (Optional)

**Trading uses real money on mainnet.** Only enable this if you understand the risks.

### 7a: Create a Proxy Wallet

You need a proxy wallet to trade. Create one using the AVE SDK:

```bash
export $(grep -v '^#' .env | xargs)
export AVE_USE_DOCKER=false
python3 ave-cloud-skill/scripts/ave_trade_rest.py create-wallet --name "chainpulse"
```

This returns JSON with `assetsId` and wallet addresses per chain. Copy the `assetsId`.

### 7b: Fund the Wallet

Send a small amount to the wallet address for the chain you want to trade on:
- **BSC**: Send 0.05 BNB to the BSC address
- **Solana**: Send 0.1 SOL to the Solana address

This is enough for ~20 small test trades. The auto-sell protection will recover most capital automatically.

### 7c: Update Configuration

Edit `.env`:

```bash
PROXY_WALLET_ASSETS_ID=paste_your_assets_id_here
AUTO_TRADE_ENABLED=true
```

Restart ChainPulse. Auto-trading will now execute for STRONG_BUY signals (score >= 75).

### 7d: Manual Trading

You can also trade manually from the dashboard:
1. Click a signal card to open the detail modal
2. Click the green "Trade" button
3. Confirm the trade (this is a real mainnet transaction)

Every trade gets mandatory auto-sell protection:
- -25% stop-loss (sells everything)
- +50% take-profit (sells half)
- +100% take-profit (sells rest)
- 15% trailing stop from peak

---

## Step 8: Monitor Positions

Active positions appear in the right panel of the dashboard:
- **Live P&L** updates every 30 seconds via batch price polling
- **Green arrow** = profitable, **Red arrow** = at a loss
- Entry price and current price shown

Trade history shows all executed trades with:
- Status (confirmed / error)
- Chain
- Clickable tx hash → opens block explorer (bscscan, solscan, etc.)

---

## Troubleshooting

### "AVE_API_KEY is not set"
You didn't set the environment variable. Check your `.env` file and make sure `run.sh` loads it.

### "Scanner finds 0 tokens"
- Check your `API_PLAN` is set correctly
- The free plan is limited to 1 request/second, so scanning is slow
- Wait 2-3 minutes for the first full cycle

### "Trade failed: Proxy wallet requires normal/pro plan"
You need `API_PLAN=normal` or `API_PLAN=pro` for proxy wallet trading.

### "Trade failed: No proxy wallet configured"
Set `PROXY_WALLET_ASSETS_ID` in `.env`. See Step 7a.

### "Trade failed: insufficient balance"
Fund your proxy wallet. See Step 7b.

### "Dashboard shows Disconnected"
The SSE connection dropped. It auto-reconnects every 5 seconds. If persistent, check that the server is still running.

### "All tokens are REJECTED"
The safety gate is strict by default. This is by design — it protects you. Tokens with high tax, honeypot flags, concentrated holders, or low liquidity get rejected. You can adjust thresholds in `app/config.py` if needed, but lowering safety thresholds is not recommended.

---

## Verifying Everything Works

### Check the API directly:

```bash
# Get recent signals
curl http://localhost:8000/api/signals | python3 -m json.tool

# Get system status
curl http://localhost:8000/api/status | python3 -m json.tool

# Analyze a specific token
curl http://localhost:8000/api/token/0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c/bsc | python3 -m json.tool

# Get active positions
curl http://localhost:8000/api/positions | python3 -m json.tool
```

### Check the SSE stream:

```bash
curl -N http://localhost:8000/api/events
# You'll see keepalive comments (:) and data events as they arrive
```

---

## What Happens When You Start ChainPulse

1. **0s** — FastAPI starts, database initializes
2. **1s** — Scanner, monitor, and WSS background tasks start
3. **1-2s** — WebSocket connects to AVE order stream (if secret key configured)
4. **2s** — Scanner begins first cycle: fetches trending tokens from BSC
5. **5-15s** — Scanner fetches from Solana, then launchpad platforms, then rank topics
6. **30-60s** — First tokens discovered, analyzer starts deep analysis (4 API calls per token)
7. **60-120s** — First signals appear in dashboard (scores, levels, safety results)
8. **120s** — First scanner cycle complete, waits for next interval
9. **Ongoing** — Monitor polls prices every 30s, checks signal outcomes every 2.5min
10. **Ongoing** — Telemetry tracks all API calls (visible in System panel)

All data is real. Every number comes from a live AVE Cloud API call on mainnet.
