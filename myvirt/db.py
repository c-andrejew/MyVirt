"""Tiny SQLite layer (users, sessions, settings, metrics history, event log)."""
import json
import os
import sqlite3
import threading
import time

from . import config

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    username   TEXT PRIMARY KEY,
    pw_hash    TEXT NOT NULL,
    created    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token      TEXT PRIMARY KEY,
    username   TEXT NOT NULL,
    expires    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS metrics_host (
    ts         INTEGER NOT NULL,
    cpu        REAL,
    mem_used   INTEGER,
    mem_total  INTEGER,
    load1      REAL,
    net_rx     REAL,
    net_tx     REAL,
    disk_rd    REAL,
    disk_wr    REAL
);
CREATE INDEX IF NOT EXISTS idx_metrics_host_ts ON metrics_host(ts);
CREATE TABLE IF NOT EXISTS metrics_vm (
    ts         INTEGER NOT NULL,
    uuid       TEXT NOT NULL,
    running    INTEGER NOT NULL,
    cpu        REAL,
    mem_used   INTEGER,
    mem_total  INTEGER,
    disk_rd    REAL,
    disk_wr    REAL,
    net_rx     REAL,
    net_tx     REAL
);
CREATE INDEX IF NOT EXISTS idx_metrics_vm_uuid_ts ON metrics_vm(uuid, ts);
CREATE INDEX IF NOT EXISTS idx_metrics_vm_ts ON metrics_vm(ts);
CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL NOT NULL,
    uuid       TEXT,
    name       TEXT,
    kind       TEXT NOT NULL,
    detail     TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
-- Disk images that are being created for a VM that is not defined yet. If the
-- service dies in between, they are deleted at the next start.
CREATE TABLE IF NOT EXISTS pending_volumes (
    path       TEXT PRIMARY KEY,
    ts         REAL NOT NULL
);
-- Settings as JSON: "net:<name>" virtual networks, "fw:<id>" firewall of a VM/container …
CREATE TABLE IF NOT EXISTS kv (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL
);
"""


def init() -> None:
    global _conn
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    _conn = sqlite3.connect(str(config.DB_PATH), check_same_thread=False, isolation_level=None)
    # holds password hashes, sessions and the keys of linked servers (WAL files inherit the mode)
    for suffix in ("", "-wal", "-shm"):
        try:
            os.chmod(str(config.DB_PATH) + suffix, 0o600)
        except OSError:
            pass
    _conn.row_factory = sqlite3.Row
    with _lock:
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA synchronous=NORMAL")
        _conn.executescript(SCHEMA)


def _c() -> sqlite3.Connection:
    if _conn is None:
        init()
    assert _conn is not None
    return _conn


def execute(sql: str, params=()) -> None:
    with _lock:
        _c().execute(sql, params)


def executemany(sql: str, rows) -> None:
    with _lock:
        c = _c()
        c.execute("BEGIN")
        try:
            c.executemany(sql, rows)
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise


def query(sql: str, params=()) -> list[dict]:
    with _lock:
        return [dict(r) for r in _c().execute(sql, params).fetchall()]


def query_one(sql: str, params=()) -> dict | None:
    rows = query(sql, params)
    return rows[0] if rows else None


def log_event(kind: str, name: str | None = None, uuid: str | None = None, detail: str = "") -> None:
    execute(
        "INSERT INTO events (ts, uuid, name, kind, detail) VALUES (?,?,?,?,?)",
        (time.time(), uuid, name, kind, detail),
    )


# ------------------------------------------------------------------ settings

def get(key: str, default=None):
    row = query_one("SELECT value FROM kv WHERE key=?", (key,))
    return json.loads(row["value"]) if row else default


def put(key: str, value) -> None:
    execute("INSERT INTO kv (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)))


def drop(key: str) -> None:
    execute("DELETE FROM kv WHERE key=?", (key,))


def scan(prefix: str) -> dict:
    """{key without prefix: value} of all settings starting with prefix."""
    rows = query("SELECT key, value FROM kv WHERE substr(key, 1, ?) = ? ORDER BY key", (len(prefix), prefix))
    return {r["key"][len(prefix):]: json.loads(r["value"]) for r in rows}
