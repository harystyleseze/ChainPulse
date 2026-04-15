#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

# Check for .env
if [ ! -f .env ]; then
    echo "Error: .env file not found. Copy .env.example to .env and fill in your keys."
    echo "  cp .env.example .env"
    exit 1
fi

# Load environment variables
set -a
source .env
set +a

# SDK runtime: use httpx async path, skip Docker re-exec
export AVE_IN_SERVER=true
export AVE_USE_DOCKER=false

# Create data directory if needed
mkdir -p data

# Install dependencies if needed
if ! python3 -c "import fastapi" 2>/dev/null; then
    echo "Installing dependencies..."
    pip install -r requirements.txt
fi

echo "Starting ChainPulse on http://localhost:8000"
exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
