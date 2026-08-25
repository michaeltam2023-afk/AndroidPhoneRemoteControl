"""P2-C structured Agent log-batch validation, persistence and queries."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from .database import Database
from .errors import VALIDATION_FAILED, ProtocolError
from .protocol import parse_utc_timestamp, utc_iso


LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR"})
COMPONENT_RE = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
EVENT_CODE_RE = re.compile(r"[A-Z][A-Z0-9_]{1,63}")
MAX_EVENTS_PER_BATCH = 256
MAX_BATCH_PAYLOAD_BYTES = 240 * 1024
MAX_DETAILS_BYTES = 8 * 1024
_SENSITIVE_DETAIL_KEYS = frozenset({"device_credential", "pairing_secret", "authorization", "password", "token"})


@dataclass(frozen=True, slots=True)
class AgentLogEntry:
    event_id: str
    occurred_at: str
    level: str
    component: str
    request_id: str
    task_id: str | None
    event_code: str
    message: str
    details: dict[str, Any]


@dataclass(frozen=True, slots=True)
class LogIngestResult:
    accepted: int
    duplicates: int


@dataclass(frozen=True, slots=True)
class StoredAgentLog:
    event_id: str
    device_id: str
    occurred_at: str
    received_at: str
    level: str
    component: str
    request_id: str
    task_id: str | None
    event_code: str
    message: str
    details: dict[str, Any]


def parse_log_batch(payload: dict[str, Any]) -> list[AgentLogEntry]:
    """Validate a bounded batch of independently de-duplicable log events."""
    entries = payload.get("entries")
    if not isinstance(entries, list) or not entries:
        raise ProtocolError(VALIDATION_FAILED, "log.batch entries must be a non-empty array")
    if len(entries) > MAX_EVENTS_PER_BATCH:
        raise ProtocolError(VALIDATION_FAILED, f"log.batch contains more than {MAX_EVENTS_PER_BATCH} entries")
    try:
        encoded = json.dumps(entries, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ProtocolError(VALIDATION_FAILED, "log.batch entries must contain JSON values") from exc
    if len(encoded) > MAX_BATCH_PAYLOAD_BYTES:
        raise ProtocolError(VALIDATION_FAILED, "log.batch entries exceed the P2-C payload limit")
    parsed = [_parse_entry(value, index) for index, value in enumerate(entries)]
    ids = [entry.event_id for entry in parsed]
    if len(ids) != len(set(ids)):
        raise ProtocolError(VALIDATION_FAILED, "log.batch contains duplicate event_id values")
    return parsed


def _parse_entry(value: object, index: int) -> AgentLogEntry:
    prefix = f"log.batch entries[{index}]"
    if not isinstance(value, dict):
        raise ProtocolError(VALIDATION_FAILED, f"{prefix} must be an object")
    level = value.get("level")
    if level not in LOG_LEVELS:
        raise ProtocolError(VALIDATION_FAILED, f"{prefix} level is invalid")
    component = value.get("component")
    if not isinstance(component, str) or not COMPONENT_RE.fullmatch(component):
        raise ProtocolError(VALIDATION_FAILED, f"{prefix} component is invalid")
    code = value.get("event_code")
    if not isinstance(code, str) or not EVENT_CODE_RE.fullmatch(code):
        raise ProtocolError(VALIDATION_FAILED, f"{prefix} event_code is invalid")
    message = value.get("message")
    if not isinstance(message, str) or not message.strip() or len(message) > 4_096:
        raise ProtocolError(VALIDATION_FAILED, f"{prefix} message is invalid")
    details = value.get("details", {})
    if not isinstance(details, dict):
        raise ProtocolError(VALIDATION_FAILED, f"{prefix} details must be an object")
    _reject_sensitive_details(details, prefix)
    try:
        encoded_details = json.dumps(details, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ProtocolError(VALIDATION_FAILED, f"{prefix} details must contain JSON values") from exc
    if len(encoded_details) > MAX_DETAILS_BYTES:
        raise ProtocolError(VALIDATION_FAILED, f"{prefix} details exceed {MAX_DETAILS_BYTES} bytes")
    return AgentLogEntry(
        event_id=_parse_uuid(value.get("event_id"), f"{prefix} event_id"),
        occurred_at=parse_utc_timestamp(value.get("occurred_at"), f"{prefix} occurred_at"),
        level=level,
        component=component,
        request_id=_parse_uuid(value.get("request_id"), f"{prefix} request_id"),
        task_id=_parse_optional_uuid(value.get("task_id"), f"{prefix} task_id"),
        event_code=code,
        message=message.strip(),
        details=details,
    )


def _parse_uuid(value: object, field_name: str) -> str:
    if not isinstance(value, str):
        raise ProtocolError(VALIDATION_FAILED, f"{field_name} must be a UUID string")
    try:
        return str(UUID(value))
    except ValueError as exc:
        raise ProtocolError(VALIDATION_FAILED, f"{field_name} is invalid") from exc


def _parse_optional_uuid(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    return _parse_uuid(value, field_name)


def _reject_sensitive_details(value: dict[str, Any], prefix: str) -> None:
    for key, nested in value.items():
        if not isinstance(key, str):
            raise ProtocolError(VALIDATION_FAILED, f"{prefix} details keys must be strings")
        if key.casefold() in _SENSITIVE_DETAIL_KEYS:
            raise ProtocolError(VALIDATION_FAILED, f"{prefix} details must not contain credential material")
        if isinstance(nested, dict):
            _reject_sensitive_details(nested, prefix)
        elif isinstance(nested, list):
            for item in nested:
                if isinstance(item, dict):
                    _reject_sensitive_details(item, prefix)


class AgentLogService:
    """Stores idempotent Agent events and exposes a small read model to the GUI."""

    def __init__(self, database: Database) -> None:
        self.database = database

    async def ingest(self, device_id: str, entries: list[AgentLogEntry]) -> LogIngestResult:
        return await self.database.transaction(lambda connection: self._ingest(connection, device_id, entries))

    def _ingest(self, connection: sqlite3.Connection, device_id: str, entries: list[AgentLogEntry]) -> LogIngestResult:
        now = utc_iso()
        accepted = 0
        for entry in entries:
            cursor = connection.execute(
                """INSERT OR IGNORE INTO agent_log_events
                   (event_id, device_id, occurred_at, received_at, level, component, request_id, task_id,
                    event_code, message, details_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    entry.event_id,
                    device_id,
                    entry.occurred_at,
                    now,
                    entry.level,
                    entry.component,
                    entry.request_id,
                    entry.task_id,
                    entry.event_code,
                    entry.message,
                    json.dumps(entry.details, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
                    now,
                    now,
                ),
            )
            accepted += max(cursor.rowcount, 0)
        return LogIngestResult(accepted=accepted, duplicates=len(entries) - accepted)

    async def list_events(self, device_id: str, level: str | None = None, limit: int = 300) -> list[StoredAgentLog]:
        if level is not None and level not in LOG_LEVELS:
            raise ValueError("unknown log level")
        safe_limit = max(1, min(int(limit), 1_000))
        where = "device_id=?"
        parameters: list[object] = [device_id]
        if level is not None:
            where += " AND level=?"
            parameters.append(level)
        parameters.append(safe_limit)
        rows = await self.database.fetchall(
            f"""SELECT event_id, device_id, occurred_at, received_at, level, component, request_id, task_id,
                       event_code, message, details_json
                  FROM agent_log_events WHERE {where}
                  ORDER BY occurred_at DESC, rowid DESC LIMIT ?""",
            parameters,
        )
        return [self._stored_from_row(row) for row in rows]

    @staticmethod
    def _stored_from_row(row: dict[str, Any]) -> StoredAgentLog:
        values = dict(row)
        details = json.loads(values.pop("details_json"))
        return StoredAgentLog(**values, details=details)
