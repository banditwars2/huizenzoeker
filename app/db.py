"""SQLite-opslag: woningen, prijsgeschiedenis, gebeurtenissen en runs."""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

from .config import settings

_lock = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    id               TEXT PRIMARY KEY,
    global_id        INTEGER,
    url              TEXT,
    title            TEXT,
    postcode         TEXT,
    city             TEXT,
    municipality     TEXT,
    neighbourhood    TEXT,
    price            INTEGER,
    price_condition  TEXT,
    living_area      INTEGER,
    plot_area        INTEGER,
    rooms            INTEGER,
    bedrooms         INTEGER,
    energy_label     TEXT,
    object_type      TEXT,
    construction     TEXT,
    status           TEXT,
    photo_id         TEXT,
    broker           TEXT,
    published_at     TEXT,
    first_seen       TEXT NOT NULL,
    last_seen        TEXT NOT NULL,
    active           INTEGER NOT NULL DEFAULT 1,
    favorite         INTEGER NOT NULL DEFAULT 0,
    hidden           INTEGER NOT NULL DEFAULT 0,
    note             TEXT,
    lat              REAL,
    lon              REAL,
    geo              TEXT             -- NULL = nog opzoeken, ok, fail
);
CREATE INDEX IF NOT EXISTS idx_listings_active ON listings(active, hidden);

CREATE TABLE IF NOT EXISTS price_history (
    listing_id  TEXT NOT NULL,
    price       INTEGER,
    seen_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_price_history ON price_history(listing_id);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id  TEXT NOT NULL,
    kind        TEXT NOT NULL,   -- new, price_down, price_up, status, offline, back
    old_value   TEXT,
    new_value   TEXT,
    at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_at ON events(at);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    ok          INTEGER,
    found       INTEGER,
    new         INTEGER,
    error       TEXT,
    kind        TEXT             -- full (alle pagina's) of quick (alleen nieuwste)
);

CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL    -- JSON
);
"""


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(settings.db_path) or ".", exist_ok=True)
    conn = sqlite3.connect(settings.db_path, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


_conn: sqlite3.Connection | None = None


def conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = _connect()
        _conn.executescript(SCHEMA)
        # kolommen die later zijn toegevoegd (bestaande databases bijwerken)
        for table, column in (("runs", "kind TEXT"), ("listings", "lat REAL"),
                              ("listings", "lon REAL"), ("listings", "geo TEXT"),
                              ("listings", "vve TEXT"), ("listings", "vve_cost REAL"),
                              ("listings", "vve_info TEXT"), ("listings", "detail_checked TEXT"),
                              ("listings", "detail_tries INTEGER"),
                              ("listings", "gone_reason TEXT"), ("listings", "sold_date TEXT"),
                              ("listings", "bike_min INTEGER"), ("listings", "bike_km REAL"),
                              ("listings", "travel_to TEXT"), ("listings", "travel_checked TEXT"),
                              ("listings", "bike_route TEXT"), ("listings", "ov_min INTEGER"),
                              ("listings", "ov_info TEXT"), ("listings", "ov_checked TEXT")):
            try:
                _conn.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
            except sqlite3.OperationalError:
                pass  # bestaat al
    return _conn


@contextmanager
def tx():
    with _lock:
        c = conn()
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise


def query(sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
    with _lock:
        return conn().execute(sql, params).fetchall()


def query_one(sql: str, params: tuple | dict = ()) -> sqlite3.Row | None:
    with _lock:
        return conn().execute(sql, params).fetchone()


def reset_for_tests() -> None:
    global _conn
    if _conn is not None:
        _conn.close()
    _conn = None
