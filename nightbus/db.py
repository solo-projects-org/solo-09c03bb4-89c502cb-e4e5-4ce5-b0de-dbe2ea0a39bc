"""SQLite persistence for the night-bus connection checker.

All service-day times are stored as integer minutes since the service day's
midnight.  Times past midnight keep counting (25:10 -> 1510).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS service_days (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    service_date  TEXT NOT NULL UNIQUE,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS routes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL,
    name        TEXT NOT NULL DEFAULT '',
    UNIQUE (code)
);

-- Published stop-time rows for the current service day.
CREATE TABLE IF NOT EXISTS stop_times (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    route_id    INTEGER NOT NULL REFERENCES routes(id),
    stop        TEXT NOT NULL,
    trip        TEXT NOT NULL,
    arrival     INTEGER NOT NULL,
    departure   INTEGER NOT NULL,
    UNIQUE (route_id, stop, trip)
);
CREATE INDEX IF NOT EXISTS idx_stop_times_route_stop
    ON stop_times(route_id, stop);

CREATE TABLE IF NOT EXISTS connections (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    stop           TEXT NOT NULL,
    arr_route      TEXT NOT NULL,
    arr_trip       TEXT NOT NULL,
    conn_route     TEXT NOT NULL,
    min_minutes    INTEGER NOT NULL,
    max_minutes    INTEGER NOT NULL,
    UNIQUE (stop, arr_route, arr_trip, conn_route)
);
CREATE INDEX IF NOT EXISTS idx_connections_routes
    ON connections(arr_route, conn_route);

-- Published, queryable connecting trips for every agreement.  Replaced in the
-- same transaction as the stop-time rows of a published batch.
CREATE TABLE IF NOT EXISTS connection_options (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    connection_id  INTEGER NOT NULL REFERENCES connections(id) ON DELETE CASCADE,
    stop           TEXT NOT NULL,
    arr_route      TEXT NOT NULL,
    arr_trip       TEXT NOT NULL,
    conn_route     TEXT NOT NULL,
    conn_trip      TEXT NOT NULL,
    arr_arrival    INTEGER NOT NULL,
    conn_arrival   INTEGER NOT NULL,
    conn_departure INTEGER NOT NULL,
    wait_minutes   INTEGER NOT NULL,
    updated_batch_id INTEGER,
    UNIQUE (connection_id, conn_trip)
);
CREATE INDEX IF NOT EXISTS idx_connection_options_conn
    ON connection_options(connection_id, conn_departure);

-- Each batch corresponds to one upload of full CSVs for selected routes.
CREATE TABLE IF NOT EXISTS batches (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    label          TEXT NOT NULL,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    checked_at     TEXT,
    -- draft | rejected | checked | stale | published
    status         TEXT NOT NULL DEFAULT 'draft',
    kind           TEXT NOT NULL DEFAULT 'upload',  -- initial | upload
    selected_routes TEXT NOT NULL DEFAULT '',  -- comma separated codes
    -- route coverage this batch checked: selected routes plus the connecting
    -- routes of every agreement it touched (needed to detect interactions)
    coverage_routes TEXT NOT NULL DEFAULT '',
    checked_version INTEGER NOT NULL DEFAULT 0,
    publish_version INTEGER,
    note           TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_batches_status ON batches(status);

-- Monotonic counter bumped by every publish.  Lets the UI show that a checked
-- batch was validated against an older published base.
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batch_rows (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id      INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    route_id      INTEGER NOT NULL REFERENCES routes(id),
    stop          TEXT NOT NULL,
    trip          TEXT NOT NULL,
    arrival       INTEGER NOT NULL,
    departure     INTEGER NOT NULL,
    UNIQUE (batch_id, route_id, stop, trip)
);
CREATE INDEX IF NOT EXISTS idx_batch_rows_batch_route
    ON batch_rows(batch_id, route_id, stop);

CREATE TABLE IF NOT EXISTS batch_connections (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id       INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    connection_id  INTEGER NOT NULL REFERENCES connections(id) ON DELETE CASCADE,
    stop           TEXT NOT NULL,
    arr_route      TEXT NOT NULL,
    arr_trip       TEXT NOT NULL,
    conn_route     TEXT NOT NULL,
    min_minutes    INTEGER NOT NULL,
    max_minutes    INTEGER NOT NULL,
    status         TEXT NOT NULL DEFAULT 'ok',   -- ok | broken
    reason         TEXT NOT NULL DEFAULT '',
    -- the published option set this verdict was computed from, for diffing
    previous_options TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_batch_connections_batch
    ON batch_connections(batch_id, status);

CREATE TABLE IF NOT EXISTS batch_options (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id       INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    connection_id  INTEGER NOT NULL REFERENCES connections(id) ON DELETE CASCADE,
    stop           TEXT NOT NULL,
    arr_route      TEXT NOT NULL,
    arr_trip       TEXT NOT NULL,
    conn_route     TEXT NOT NULL,
    conn_trip      TEXT NOT NULL,
    arr_arrival    INTEGER NOT NULL,
    conn_arrival   INTEGER NOT NULL,
    conn_departure INTEGER NOT NULL,
    wait_minutes   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_batch_options_conn
    ON batch_options(batch_id, connection_id);

CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    kind        TEXT NOT NULL,
    detail      TEXT NOT NULL DEFAULT ''
);
"""


def connect(path: str) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def init_db(path: str) -> None:
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()
