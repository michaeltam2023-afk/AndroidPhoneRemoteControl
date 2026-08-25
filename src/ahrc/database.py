"""Small asynchronous SQLite repository for the initial P1 control core."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any, Iterable

from loguru import logger


SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS devices (
    device_id TEXT PRIMARY KEY,
    organization_id TEXT NULL,
    name TEXT NULL,
    brand TEXT NULL,
    model TEXT NULL,
    status TEXT NOT NULL,
    public_key_fingerprint TEXT NOT NULL UNIQUE,
    credential_hash TEXT NOT NULL,
    last_online_at TEXT NULL,
    current_config_version INTEGER NULL,
    lease_id TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS device_sessions (
    session_id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL REFERENCES devices(device_id),
    connected_at TEXT NOT NULL,
    disconnected_at TEXT NULL,
    remote_address TEXT NULL,
    agent_version TEXT NULL,
    protocol_version INTEGER NOT NULL,
    disconnect_reason TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pairing_sessions (
    pairing_id TEXT PRIMARY KEY,
    secret_hash TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    status TEXT NOT NULL,
    failure_count INTEGER NOT NULL DEFAULT 0,
    pending_device_json TEXT NULL,
    approved_device_id TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_events (
    event_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    result TEXT NOT NULL,
    details_json TEXT NOT NULL,
    occurred_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_device_sessions_device ON device_sessions(device_id, connected_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_request ON audit_events(request_id, occurred_at);
"""


class Database:
    """Serializes SQLite access and moves each blocking operation off the event loop."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._connection: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()

    async def initialize(self) -> None:
        await self._run(self._initialize, self.path.parent)
        logger.info("database initialized: path={}", self.path)

    def _initialize(self, parent: Path) -> None:
        parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.executescript(SCHEMA)
        self._connection.commit()

    async def close(self) -> None:
        if self._connection is not None:
            await self._run(self._connection.close)
            self._connection = None
            logger.info("database closed: path={}", self.path)

    async def execute(self, sql: str, parameters: Iterable[Any] = ()) -> int:
        return await self._run(self._execute, sql, tuple(parameters))

    def _execute(self, sql: str, parameters: tuple[Any, ...]) -> int:
        connection = self._require_connection()
        cursor = connection.execute(sql, parameters)
        connection.commit()
        return cursor.rowcount

    async def fetchone(self, sql: str, parameters: Iterable[Any] = ()) -> dict[str, Any] | None:
        return await self._run(self._fetchone, sql, tuple(parameters))

    def _fetchone(self, sql: str, parameters: tuple[Any, ...]) -> dict[str, Any] | None:
        row = self._require_connection().execute(sql, parameters).fetchone()
        return dict(row) if row is not None else None

    async def fetchall(self, sql: str, parameters: Iterable[Any] = ()) -> list[dict[str, Any]]:
        return await self._run(self._fetchall, sql, tuple(parameters))

    def _fetchall(self, sql: str, parameters: tuple[Any, ...]) -> list[dict[str, Any]]:
        rows = self._require_connection().execute(sql, parameters).fetchall()
        return [dict(row) for row in rows]

    async def _run(self, function: Any, *args: Any) -> Any:
        async with self._lock:
            return await asyncio.to_thread(function, *args)

    def _require_connection(self) -> sqlite3.Connection:
        if self._connection is None:
            raise RuntimeError("database is not initialized")
        return self._connection
