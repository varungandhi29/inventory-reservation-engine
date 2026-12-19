"""SQLite database connection management and schema initialization."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .config import EngineConfig

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS skus (
    sku TEXT PRIMARY KEY,
    name_key TEXT NOT NULL,
    size TEXT NOT NULL,
    color_key TEXT NOT NULL,
    available_qty INTEGER NOT NULL CHECK (available_qty >= 0),
    reserved_qty INTEGER NOT NULL CHECK (reserved_qty >= 0),
    committed_qty INTEGER NOT NULL CHECK (committed_qty >= 0),
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reservations (
    reservation_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'CONFIRMED', 'RELEASED', 'EXPIRED')),
    locale TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    resolved_at TEXT NULL
);

CREATE INDEX IF NOT EXISTS idx_reservations_status_expires
    ON reservations (status, expires_at);

CREATE INDEX IF NOT EXISTS idx_reservations_order_id
    ON reservations (order_id);

CREATE TABLE IF NOT EXISTS reservation_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reservation_id TEXT NOT NULL,
    sku TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    UNIQUE (reservation_id, sku),
    FOREIGN KEY (reservation_id) REFERENCES reservations (reservation_id) ON DELETE CASCADE,
    FOREIGN KEY (sku) REFERENCES skus (sku)
);

CREATE INDEX IF NOT EXISTS idx_reservation_items_sku
    ON reservation_items (sku);

CREATE TABLE IF NOT EXISTS inventory_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku TEXT NOT NULL,
    reservation_id TEXT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN ('RESTOCK', 'RESERVE', 'CONFIRM', 'RELEASE', 'EXPIRE')),
    delta_available INTEGER NOT NULL,
    delta_reserved INTEGER NOT NULL,
    delta_committed INTEGER NOT NULL,
    version_after INTEGER NOT NULL,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (sku) REFERENCES skus (sku)
);

CREATE INDEX IF NOT EXISTS idx_inventory_events_sku
    ON inventory_events (sku);
"""


def create_connection(config: EngineConfig) -> sqlite3.Connection:
    """Create a tuned SQLite connection with manual transaction control and WAL mode."""
    db_path = config.db_path
    if db_path != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(
        db_path,
        timeout=config.sqlite_busy_timeout_ms / 1000.0,
        isolation_level=None,  # explicit BEGIN IMMEDIATE / COMMIT / ROLLBACK
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute(f"PRAGMA busy_timeout = {int(config.sqlite_busy_timeout_ms)};")
    if db_path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
    return conn


def initialize_schema(config: EngineConfig) -> None:
    """Create tables and indexes idempotently using a short-lived connection."""
    conn = create_connection(config)
    try:
        conn.executescript(SCHEMA_SQL)
    finally:
        conn.close()
