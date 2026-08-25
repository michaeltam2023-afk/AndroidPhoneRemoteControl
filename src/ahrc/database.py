"""Small asynchronous SQLite repository for the initial P1 control core."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any, Callable, Iterable, TypeVar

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
CREATE TABLE IF NOT EXISTS device_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL REFERENCES devices(device_id),
    collected_at TEXT NOT NULL,
    hardware_json TEXT NOT NULL,
    system_json TEXT NOT NULL,
    network_json TEXT NOT NULL,
    agent_json TEXT NOT NULL,
    applications_json TEXT NOT NULL,
    applications_included INTEGER NOT NULL,
    applications_unavailable_reason TEXT NULL,
    content_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS installed_apps (
    device_id TEXT NOT NULL REFERENCES devices(device_id),
    package_name TEXT NOT NULL,
    app_name TEXT NULL,
    version_name TEXT NULL,
    version_code INTEGER NULL,
    is_system_app INTEGER NULL,
    first_install_at TEXT NULL,
    last_update_at TEXT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NULL,
    last_snapshot_id TEXT NULL REFERENCES device_snapshots(snapshot_id),
    is_present INTEGER NOT NULL DEFAULT 1,
    unavailable_reason TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (device_id, package_name)
);
CREATE TABLE IF NOT EXISTS configs (
    config_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    issued_at TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (config_id, version)
);
CREATE TABLE IF NOT EXISTS device_config_receipts (
    device_id TEXT NOT NULL REFERENCES devices(device_id),
    config_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    status TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    sent_at TEXT NULL,
    applied_at TEXT NULL,
    error_code TEXT NULL,
    error_message TEXT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (device_id, config_id, version),
    FOREIGN KEY (config_id, version) REFERENCES configs(config_id, version)
);
CREATE TABLE IF NOT EXISTS agent_log_events (
    event_id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL REFERENCES devices(device_id),
    occurred_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    level TEXT NOT NULL,
    component TEXT NOT NULL,
    request_id TEXT NOT NULL,
    task_id TEXT NULL,
    event_code TEXT NOT NULL,
    message TEXT NOT NULL,
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id TEXT PRIMARY KEY,
    organization_id TEXT NULL,
    artifact_type TEXT NOT NULL,
    sha256 TEXT NOT NULL UNIQUE,
    size_bytes INTEGER NOT NULL,
    relative_path TEXT NOT NULL UNIQUE,
    metadata_json TEXT NOT NULL,
    status TEXT NOT NULL,
    retention_until TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    organization_id TEXT NULL,
    kind TEXT NOT NULL,
    parameters_json TEXT NOT NULL,
    request_id TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    timeout_seconds INTEGER NOT NULL,
    max_attempts INTEGER NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_executions (
    execution_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    device_id TEXT NOT NULL REFERENCES devices(device_id),
    status TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    dispatched_at TEXT NULL,
    accepted_at TEXT NULL,
    started_at TEXT NULL,
    finished_at TEXT NULL,
    error_code TEXT NULL,
    error_message TEXT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (device_id, idempotency_key)
);
CREATE TABLE IF NOT EXISTS task_events (
    event_id TEXT PRIMARY KEY,
    execution_id TEXT NOT NULL REFERENCES task_executions(execution_id),
    sequence INTEGER NOT NULL,
    occurred_at TEXT NOT NULL,
    level TEXT NOT NULL,
    event_type TEXT NOT NULL,
    content_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (execution_id, sequence)
);
CREATE INDEX IF NOT EXISTS idx_device_sessions_device ON device_sessions(device_id, connected_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_request ON audit_events(request_id, occurred_at);
CREATE INDEX IF NOT EXISTS idx_device_snapshots_device ON device_snapshots(device_id, collected_at DESC);
CREATE INDEX IF NOT EXISTS idx_installed_apps_device ON installed_apps(device_id, is_present, package_name);
CREATE INDEX IF NOT EXISTS idx_device_config_receipts_device ON device_config_receipts(device_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_device_config_receipts_request ON device_config_receipts(request_id);
CREATE INDEX IF NOT EXISTS idx_agent_log_events_device_time ON agent_log_events(device_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_log_events_request ON agent_log_events(request_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_artifacts_type_created ON artifacts(artifact_type, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_status_created ON tasks(status, created_at);
CREATE INDEX IF NOT EXISTS idx_task_executions_task ON task_executions(task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_task_executions_device_status ON task_executions(device_id, status, created_at);
CREATE INDEX IF NOT EXISTS idx_task_events_execution ON task_events(execution_id, sequence);
"""

T = TypeVar("T")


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
        self._migrate_inventory_schema(self._connection)
        self._connection.commit()

    @staticmethod
    def _migrate_inventory_schema(connection: sqlite3.Connection) -> None:
        """Apply additive P2-A migrations for databases created during development."""
        snapshot_columns = {row["name"] for row in connection.execute("PRAGMA table_info(device_snapshots)")}
        if "applications_unavailable_reason" not in snapshot_columns:
            connection.execute("ALTER TABLE device_snapshots ADD COLUMN applications_unavailable_reason TEXT NULL")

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

    async def transaction(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        """Run related reads and writes as one SQLite transaction off the UI loop."""
        async with self._lock:
            return await asyncio.to_thread(self._transaction, operation)

    def _transaction(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        connection = self._require_connection()
        try:
            connection.execute("BEGIN")
            result = operation(connection)
            connection.commit()
            return result
        except Exception:
            connection.rollback()
            raise

    async def _run(self, function: Any, *args: Any) -> Any:
        async with self._lock:
            return await asyncio.to_thread(function, *args)

    def _require_connection(self) -> sqlite3.Connection:
        if self._connection is None:
            raise RuntimeError("database is not initialized")
        return self._connection
