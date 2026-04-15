from __future__ import annotations

"""SQLite database for ChainPulse.

Three tables: signals, trades, positions.
Uses aiosqlite for non-blocking access from the async FastAPI app.
"""

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any

import aiosqlite

from app import config

logger = logging.getLogger(__name__)

_db: aiosqlite.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    address TEXT NOT NULL,
    chain TEXT NOT NULL,
    symbol TEXT DEFAULT '',
    name TEXT DEFAULT '',
    score INTEGER NOT NULL,
    level TEXT NOT NULL,
    risk_level TEXT DEFAULT 'UNKNOWN',
    honeypot INTEGER DEFAULT 0,
    buy_tax REAL DEFAULT 0,
    sell_tax REAL DEFAULT 0,
    top10_concentration REAL DEFAULT 0,
    holder_count INTEGER DEFAULT 0,
    tvl REAL DEFAULT 0,
    mcap REAL DEFAULT 0,
    volume_24h REAL DEFAULT 0,
    price_usd REAL DEFAULT 0,
    price_change_24h REAL DEFAULT 0,
    reasons TEXT DEFAULT '[]',
    ave_pro_link TEXT DEFAULT '',
    rejection_reason TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    price_after_1h REAL DEFAULT NULL,
    price_after_24h REAL DEFAULT NULL,
    outcome_1h TEXT DEFAULT NULL,
    outcome_24h TEXT DEFAULT NULL
);

CREATE INDEX IF NOT EXISTS idx_signals_chain_address
    ON signals(chain, address);
CREATE INDEX IF NOT EXISTS idx_signals_created_at
    ON signals(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_signals_level
    ON signals(level);

CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id INTEGER REFERENCES signals(id),
    order_id TEXT NOT NULL DEFAULT '',
    assets_id TEXT NOT NULL,
    chain TEXT NOT NULL,
    token_address TEXT NOT NULL,
    symbol TEXT DEFAULT '',
    side TEXT NOT NULL,
    in_amount TEXT DEFAULT '',
    out_amount TEXT DEFAULT '',
    tx_hash TEXT DEFAULT '',
    tx_price_usd TEXT DEFAULT '',
    status TEXT DEFAULT 'submitted',
    auto_sell_rules TEXT DEFAULT '[]',
    error_message TEXT DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_trades_status
    ON trades(status);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id INTEGER REFERENCES trades(id),
    token_address TEXT NOT NULL,
    chain TEXT NOT NULL,
    symbol TEXT DEFAULT '',
    entry_price_usd REAL DEFAULT 0,
    current_price_usd REAL DEFAULT 0,
    quantity TEXT DEFAULT '0',
    unrealized_pnl_pct REAL DEFAULT 0,
    status TEXT DEFAULT 'active',
    opened_at TEXT NOT NULL,
    closed_at TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_positions_status
    ON positions(status);
"""


def _now() -> str:
    """UTC ISO timestamp."""
    return datetime.now(timezone.utc).isoformat()


async def init():
    """Initialize database connection and create tables."""
    global _db
    db_dir = os.path.dirname(config.DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    _db = await aiosqlite.connect(config.DB_PATH)
    _db.row_factory = aiosqlite.Row
    await _db.executescript(SCHEMA)
    await _db.commit()
    logger.info("Database initialized at %s", config.DB_PATH)


async def close():
    """Close database connection."""
    global _db
    if _db:
        await _db.close()
        _db = None


def _get_db() -> aiosqlite.Connection:
    if _db is None:
        raise RuntimeError("Database not initialized. Call db.init() first.")
    return _db


# ── Signals ────────────────────────────────────────────────

async def insert_signal(
    address: str, chain: str, symbol: str, name: str,
    score: int, level: str, risk_level: str, honeypot: bool,
    buy_tax: float, sell_tax: float, top10_concentration: float,
    holder_count: int, tvl: float, mcap: float, volume_24h: float,
    price_usd: float, price_change_24h: float,
    reasons: list[str], rejection_reason: str = "",
) -> int:
    """Insert a new signal and return its ID."""
    db = _get_db()
    ave_link = config.AVE_PRO_LINK_TEMPLATE.format(address=address, chain=chain)
    cursor = await db.execute(
        """INSERT INTO signals (
            address, chain, symbol, name, score, level, risk_level,
            honeypot, buy_tax, sell_tax, top10_concentration, holder_count,
            tvl, mcap, volume_24h, price_usd, price_change_24h,
            reasons, ave_pro_link, rejection_reason, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            address, chain, symbol, name, score, level, risk_level,
            int(honeypot), buy_tax, sell_tax, top10_concentration, holder_count,
            tvl, mcap, volume_24h, price_usd, price_change_24h,
            json.dumps(reasons), ave_link, rejection_reason, _now(),
        ),
    )
    await db.commit()
    return cursor.lastrowid


async def get_recent_signals(limit: int = 50) -> list[dict[str, Any]]:
    """Get most recent signals, newest first."""
    db = _get_db()
    cursor = await db.execute(
        "SELECT * FROM signals ORDER BY created_at DESC LIMIT ?", (limit,)
    )
    rows = await cursor.fetchall()
    return [_row_to_dict(r) for r in rows]


async def get_signal(signal_id: int) -> dict[str, Any] | None:
    """Get a single signal by ID."""
    db = _get_db()
    cursor = await db.execute("SELECT * FROM signals WHERE id = ?", (signal_id,))
    row = await cursor.fetchone()
    return _row_to_dict(row) if row else None


async def was_recently_analyzed(address: str, chain: str) -> bool:
    """Check if a token was analyzed within ANALYSIS_CACHE_TTL_SECONDS."""
    db = _get_db()
    cursor = await db.execute(
        """SELECT created_at FROM signals
           WHERE address = ? AND chain = ?
           ORDER BY created_at DESC LIMIT 1""",
        (address, chain),
    )
    row = await cursor.fetchone()
    if not row:
        return False
    last_at = datetime.fromisoformat(row["created_at"])
    elapsed = (datetime.now(timezone.utc) - last_at).total_seconds()
    return elapsed < config.ANALYSIS_CACHE_TTL_SECONDS


async def count_signals() -> int:
    db = _get_db()
    cursor = await db.execute("SELECT COUNT(*) FROM signals")
    row = await cursor.fetchone()
    return row[0]


async def get_signals_needing_outcome(hours: float = 1.0,
                                      column: str = "price_after_1h") -> list[dict]:
    """Get signals older than `hours` that don't have an outcome yet."""
    db = _get_db()
    cursor = await db.execute(
        f"""SELECT id, address, chain, price_usd, level FROM signals
            WHERE {column} IS NULL
              AND level NOT IN ('REJECTED', 'SKIP')
              AND price_usd > 0
              AND created_at < datetime('now', ?)
            ORDER BY created_at ASC LIMIT 20""",
        (f"-{hours} hours",),
    )
    rows = await cursor.fetchall()
    return [_row_to_dict(r) for r in rows]


async def update_signal_outcome(signal_id: int, column: str,
                                new_price: float, outcome: str):
    """Store a signal's outcome (win/loss) at a time checkpoint."""
    db = _get_db()
    outcome_col = column.replace("price_after", "outcome")
    await db.execute(
        f"UPDATE signals SET {column} = ?, {outcome_col} = ? WHERE id = ?",
        (new_price, outcome, signal_id),
    )
    await db.commit()


async def get_signal_accuracy() -> dict[str, Any]:
    """Calculate overall signal accuracy stats."""
    db = _get_db()
    cursor = await db.execute(
        """SELECT
            COUNT(*) as total,
            SUM(CASE WHEN outcome_1h = 'win' THEN 1 ELSE 0 END) as wins_1h,
            SUM(CASE WHEN outcome_1h = 'loss' THEN 1 ELSE 0 END) as losses_1h,
            SUM(CASE WHEN outcome_24h = 'win' THEN 1 ELSE 0 END) as wins_24h,
            SUM(CASE WHEN outcome_24h = 'loss' THEN 1 ELSE 0 END) as losses_24h
           FROM signals
           WHERE level NOT IN ('REJECTED', 'SKIP')"""
    )
    row = await cursor.fetchone()
    if not row:
        return {"total": 0, "accuracy_1h": 0, "accuracy_24h": 0}
    total = row["total"] or 0
    wins_1h = row["wins_1h"] or 0
    losses_1h = row["losses_1h"] or 0
    wins_24h = row["wins_24h"] or 0
    losses_24h = row["losses_24h"] or 0
    tracked_1h = wins_1h + losses_1h
    tracked_24h = wins_24h + losses_24h
    return {
        "total_scored": total,
        "tracked_1h": tracked_1h,
        "accuracy_1h": round(wins_1h / max(tracked_1h, 1) * 100, 1),
        "tracked_24h": tracked_24h,
        "accuracy_24h": round(wins_24h / max(tracked_24h, 1) * 100, 1),
    }


# ── Trades ─────────────────────────────────────────────────

async def insert_trade(
    signal_id: int, order_id: str, assets_id: str,
    chain: str, token_address: str, symbol: str, side: str,
    in_amount: str, auto_sell_rules: list[dict],
) -> int:
    """Insert a new trade and return its ID."""
    db = _get_db()
    cursor = await db.execute(
        """INSERT INTO trades (
            signal_id, order_id, assets_id, chain, token_address, symbol,
            side, in_amount, auto_sell_rules, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            signal_id, order_id, assets_id, chain, token_address, symbol,
            side, in_amount, json.dumps(auto_sell_rules), _now(),
        ),
    )
    await db.commit()
    return cursor.lastrowid


async def update_trade_status(
    trade_id: int, status: str, tx_hash: str = "",
    tx_price_usd: str = "", out_amount: str = "",
    error_message: str = "",
):
    """Update trade status after order confirmation or error."""
    db = _get_db()
    await db.execute(
        """UPDATE trades SET status = ?, tx_hash = ?, tx_price_usd = ?,
           out_amount = ?, error_message = ? WHERE id = ?""",
        (status, tx_hash, tx_price_usd, out_amount, error_message, trade_id),
    )
    await db.commit()


async def get_recent_trades(limit: int = 50) -> list[dict[str, Any]]:
    db = _get_db()
    cursor = await db.execute(
        "SELECT * FROM trades ORDER BY created_at DESC LIMIT ?", (limit,)
    )
    rows = await cursor.fetchall()
    return [_row_to_dict(r) for r in rows]


async def count_trades() -> int:
    db = _get_db()
    cursor = await db.execute("SELECT COUNT(*) FROM trades")
    row = await cursor.fetchone()
    return row[0]


# ── Positions ──────────────────────────────────────────────

async def insert_position(
    trade_id: int, token_address: str, chain: str, symbol: str,
    entry_price_usd: float, quantity: str,
) -> int:
    """Insert a new active position and return its ID."""
    db = _get_db()
    cursor = await db.execute(
        """INSERT INTO positions (
            trade_id, token_address, chain, symbol,
            entry_price_usd, current_price_usd, quantity, status, opened_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)""",
        (trade_id, token_address, chain, symbol,
         entry_price_usd, entry_price_usd, quantity, _now()),
    )
    await db.commit()
    return cursor.lastrowid


async def get_active_positions() -> list[dict[str, Any]]:
    db = _get_db()
    cursor = await db.execute(
        "SELECT * FROM positions WHERE status = 'active' ORDER BY opened_at DESC"
    )
    rows = await cursor.fetchall()
    return [_row_to_dict(r) for r in rows]


async def update_position_price(position_id: int, current_price: float,
                                unrealized_pnl_pct: float):
    """Update live price and unrealized P&L for a position."""
    db = _get_db()
    await db.execute(
        """UPDATE positions SET current_price_usd = ?, unrealized_pnl_pct = ?
           WHERE id = ?""",
        (current_price, unrealized_pnl_pct, position_id),
    )
    await db.commit()


async def close_position(position_id: int):
    """Mark a position as closed."""
    db = _get_db()
    await db.execute(
        "UPDATE positions SET status = 'closed', closed_at = ? WHERE id = ?",
        (_now(), position_id),
    )
    await db.commit()


async def count_active_positions() -> int:
    db = _get_db()
    cursor = await db.execute(
        "SELECT COUNT(*) FROM positions WHERE status = 'active'"
    )
    row = await cursor.fetchone()
    return row[0]


# ── Helpers ────────────────────────────────────────────────

def _row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    """Convert a Row to a plain dict, parsing JSON fields."""
    d = dict(row)
    for key in ("reasons", "auto_sell_rules"):
        if key in d and isinstance(d[key], str):
            try:
                d[key] = json.loads(d[key])
            except (json.JSONDecodeError, TypeError):
                pass
    return d
