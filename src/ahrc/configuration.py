"""P2-B versioned Agent configuration validation, delivery and receipts."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from loguru import logger

from .database import Database
from .errors import DEVICE_OFFLINE, VALIDATION_FAILED, ProtocolError
from .protocol import parse_utc_timestamp, utc_iso

ConfigurationSender = Callable[[str, "AgentConfiguration", str], Awaitable[bool]]
CONFIG_ID_RE = re.compile(r"[a-z][a-z0-9-]{0,63}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR"})


@dataclass(frozen=True, slots=True)
class AgentConfiguration:
    config_id: str
    version: int
    issued_at: str
    payload_sha256: str
    payload: dict[str, Any]

    def canonical_payload_json(self) -> str:
        return canonical_json(self.payload)

    def as_payload(self) -> dict[str, Any]:
        return {
            "config_id": self.config_id,
            "version": self.version,
            "issued_at": self.issued_at,
            "payload_sha256": self.payload_sha256,
            "payload": self.payload,
        }


@dataclass(frozen=True, slots=True)
class ConfigReceipt:
    config_id: str
    version: int
    payload_sha256: str
    applied_at: str | None
    failed_at: str | None
    error_code: str | None
    error_message: str | None
    already_applied: bool = False


@dataclass(frozen=True, slots=True)
class DeviceConfigurationState:
    config_id: str
    version: int
    status: str
    request_id: str
    payload_sha256: str
    issued_at: str
    sent_at: str | None
    applied_at: str | None
    error_code: str | None
    error_message: str | None


def canonical_json(value: Any) -> str:
    """Produce the cross-platform JSON representation used for SHA-256."""
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ProtocolError(VALIDATION_FAILED, "configuration payload must contain JSON values") from exc


def parse_config_apply(payload: dict[str, Any]) -> AgentConfiguration:
    config_id = _parse_config_id(payload.get("config_id"), "config.apply config_id")
    version = _parse_version(payload.get("version"), "config.apply version")
    issued_at = parse_utc_timestamp(payload.get("issued_at"), "config.apply issued_at")
    payload_sha256 = _parse_sha256(payload.get("payload_sha256"), "config.apply payload_sha256")
    config_payload = payload.get("payload")
    if not isinstance(config_payload, dict):
        raise ProtocolError(VALIDATION_FAILED, "config.apply payload must be an object")
    _validate_config_payload(config_payload)
    calculated_hash = hashlib.sha256(canonical_json(config_payload).encode("utf-8")).hexdigest()
    if calculated_hash != payload_sha256:
        raise ProtocolError(VALIDATION_FAILED, "config.apply payload_sha256 does not match payload")
    return AgentConfiguration(config_id, version, issued_at, payload_sha256, config_payload)


def parse_config_applied(payload: dict[str, Any]) -> ConfigReceipt:
    return ConfigReceipt(
        config_id=_parse_config_id(payload.get("config_id"), "config.applied config_id"),
        version=_parse_version(payload.get("version"), "config.applied version"),
        payload_sha256=_parse_sha256(payload.get("payload_sha256"), "config.applied payload_sha256"),
        applied_at=parse_utc_timestamp(payload.get("applied_at"), "config.applied applied_at"),
        failed_at=None,
        error_code=None,
        error_message=None,
        already_applied=payload.get("already_applied", False) is True,
    )


def parse_config_apply_failed(payload: dict[str, Any]) -> ConfigReceipt:
    code = payload.get("error_code")
    message = payload.get("error_message")
    if not isinstance(code, str) or not re.fullmatch(r"[A-Z_]{3,64}", code):
        raise ProtocolError(VALIDATION_FAILED, "config.apply.failed error_code is invalid")
    if not isinstance(message, str) or not message.strip() or len(message) > 4_096:
        raise ProtocolError(VALIDATION_FAILED, "config.apply.failed error_message is invalid")
    return ConfigReceipt(
        config_id=_parse_config_id(payload.get("config_id"), "config.apply.failed config_id"),
        version=_parse_version(payload.get("version"), "config.apply.failed version"),
        payload_sha256=_parse_sha256(payload.get("payload_sha256"), "config.apply.failed payload_sha256"),
        applied_at=None,
        failed_at=parse_utc_timestamp(payload.get("failed_at"), "config.apply.failed failed_at"),
        error_code=code,
        error_message=message.strip(),
    )


def _parse_config_id(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not CONFIG_ID_RE.fullmatch(value):
        raise ProtocolError(VALIDATION_FAILED, f"{field_name} is invalid")
    return value


def _parse_version(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 2_147_483_647:
        raise ProtocolError(VALIDATION_FAILED, f"{field_name} is invalid")
    return value


def _parse_sha256(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not SHA256_RE.fullmatch(value):
        raise ProtocolError(VALIDATION_FAILED, f"{field_name} must be a lowercase SHA-256 hex string")
    return value


def _validate_config_payload(payload: dict[str, Any]) -> None:
    heartbeat = payload.get("heartbeat_seconds")
    if isinstance(heartbeat, bool) or not isinstance(heartbeat, int) or not 5 <= heartbeat <= 3_600:
        raise ProtocolError(VALIDATION_FAILED, "configuration heartbeat_seconds must be an integer between 5 and 3600")
    inventory_interval = payload.get("inventory_interval_hours")
    if isinstance(inventory_interval, bool) or not isinstance(inventory_interval, int) or not 1 <= inventory_interval <= 168:
        raise ProtocolError(VALIDATION_FAILED, "configuration inventory_interval_hours must be an integer between 1 and 168")
    log_level = payload.get("log_level")
    if log_level not in LOG_LEVELS:
        raise ProtocolError(VALIDATION_FAILED, "configuration log_level is invalid")
    scripts = payload.get("allowed_script_ids")
    if not isinstance(scripts, list) or len(scripts) > 100:
        raise ProtocolError(VALIDATION_FAILED, "configuration allowed_script_ids is invalid")
    if any(not isinstance(script_id, str) or not script_id.strip() or len(script_id) > 128 for script_id in scripts):
        raise ProtocolError(VALIDATION_FAILED, "configuration allowed_script_ids is invalid")
    if len(scripts) != len(set(scripts)):
        raise ProtocolError(VALIDATION_FAILED, "configuration allowed_script_ids contains duplicates")


class ConfigurationService:
    def __init__(self, database: Database, sender: ConfigurationSender | None = None) -> None:
        self.database = database
        self.sender = sender

    def set_sender(self, sender: ConfigurationSender) -> None:
        self.sender = sender

    async def dispatch(self, device_id: str, configuration: AgentConfiguration) -> str:
        """Persist the immutable revision and stage a device receipt before sending."""
        if self.sender is None:
            raise ProtocolError(DEVICE_OFFLINE, "configuration transport is unavailable")
        request_id = str(uuid4())
        sent_at = utc_iso()
        await self.database.transaction(
            lambda connection: self._stage_dispatch(connection, device_id, configuration, request_id, sent_at)
        )
        sent = await self.sender(device_id, configuration, request_id)
        if not sent:
            await self.database.transaction(
                lambda connection: self._record_dispatch_failure(
                    connection, device_id, configuration, request_id, "DEVICE_OFFLINE", "device is offline", utc_iso()
                )
            )
            await self._audit(request_id, device_id, "failed", {"code": DEVICE_OFFLINE})
            raise ProtocolError(DEVICE_OFFLINE, "device is offline; configuration was not sent")
        await self._audit(request_id, device_id, "dispatched", {"config_id": configuration.config_id, "version": configuration.version})
        logger.info(
            "configuration dispatched: device_id={}, config_id={}, version={}, request_id={}",
            device_id,
            configuration.config_id,
            configuration.version,
            request_id,
        )
        return request_id

    async def record_applied(self, device_id: str, request_id: str, receipt: ConfigReceipt) -> None:
        await self.database.transaction(lambda connection: self._record_receipt(connection, device_id, request_id, receipt, "applied"))

    async def record_failed(self, device_id: str, request_id: str, receipt: ConfigReceipt) -> None:
        await self.database.transaction(lambda connection: self._record_receipt(connection, device_id, request_id, receipt, "failed"))

    async def latest_device_state(self, device_id: str) -> DeviceConfigurationState | None:
        row = await self.database.fetchone(
            """SELECT config_id, version, status, request_id, payload_sha256, issued_at, sent_at, applied_at, error_code, error_message
               FROM device_config_receipts WHERE device_id=?
               ORDER BY updated_at DESC, rowid DESC LIMIT 1""",
            (device_id,),
        )
        return self._state_from_row(row) if row is not None else None

    async def next_version(self, config_id: str) -> int:
        safe_id = _parse_config_id(config_id, "config_id")
        row = await self.database.fetchone("SELECT MAX(version) AS version FROM configs WHERE config_id=?", (safe_id,))
        return int(row["version"] or 0) + 1 if row is not None else 1

    def _stage_dispatch(
        self, connection: sqlite3.Connection, device_id: str, configuration: AgentConfiguration, request_id: str, sent_at: str
    ) -> None:
        if connection.execute("SELECT 1 FROM devices WHERE device_id=?", (device_id,)).fetchone() is None:
            raise ProtocolError(VALIDATION_FAILED, "configuration target device does not exist")
        current = connection.execute(
            "SELECT payload_sha256 FROM configs WHERE config_id=? AND version=?", (configuration.config_id, configuration.version)
        ).fetchone()
        if current is not None and current["payload_sha256"] != configuration.payload_sha256:
            raise ProtocolError(VALIDATION_FAILED, "configuration revision already exists with different content")
        now = utc_iso()
        connection.execute(
            """INSERT INTO configs (config_id, version, issued_at, payload_sha256, payload_json, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 'ready', ?, ?)
               ON CONFLICT(config_id, version) DO UPDATE SET updated_at=excluded.updated_at""",
            (
                configuration.config_id,
                configuration.version,
                configuration.issued_at,
                configuration.payload_sha256,
                configuration.canonical_payload_json(),
                now,
                now,
            ),
        )
        connection.execute(
            """INSERT INTO device_config_receipts
               (device_id, config_id, version, request_id, status, payload_sha256, issued_at, sent_at,
                applied_at, error_code, error_message, result_json, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'dispatched', ?, ?, ?, NULL, NULL, NULL, '{}', ?, ?)
               ON CONFLICT(device_id, config_id, version) DO UPDATE SET
                 request_id=excluded.request_id, status='dispatched', payload_sha256=excluded.payload_sha256,
                 issued_at=excluded.issued_at, sent_at=excluded.sent_at, applied_at=NULL, error_code=NULL,
                 error_message=NULL, result_json='{}', updated_at=excluded.updated_at""",
            (device_id, configuration.config_id, configuration.version, request_id, configuration.payload_sha256, configuration.issued_at, sent_at, now, now),
        )

    @staticmethod
    def _record_dispatch_failure(
        connection: sqlite3.Connection,
        device_id: str,
        configuration: AgentConfiguration,
        request_id: str,
        code: str,
        message: str,
        failed_at: str,
    ) -> None:
        connection.execute(
            """UPDATE device_config_receipts
               SET status='failed', error_code=?, error_message=?, result_json=?, updated_at=?
               WHERE device_id=? AND config_id=? AND version=? AND request_id=?""",
            (
                code,
                message,
                json.dumps({"failed_at": failed_at, "code": code}, separators=(",", ":")),
                failed_at,
                device_id,
                configuration.config_id,
                configuration.version,
                request_id,
            ),
        )

    @staticmethod
    def _record_receipt(
        connection: sqlite3.Connection, device_id: str, request_id: str, receipt: ConfigReceipt, status: str
    ) -> None:
        revision = connection.execute(
            "SELECT payload_sha256 FROM configs WHERE config_id=? AND version=?", (receipt.config_id, receipt.version)
        ).fetchone()
        if revision is None or revision["payload_sha256"] != receipt.payload_sha256:
            raise ProtocolError(VALIDATION_FAILED, "configuration receipt does not match a dispatched revision")
        current = connection.execute(
            "SELECT request_id FROM device_config_receipts WHERE device_id=? AND config_id=? AND version=?",
            (device_id, receipt.config_id, receipt.version),
        ).fetchone()
        if current is None or current["request_id"] != request_id:
            raise ProtocolError(VALIDATION_FAILED, "configuration receipt does not match the dispatch request")
        now = utc_iso()
        if status == "applied":
            connection.execute(
                """UPDATE device_config_receipts
                   SET status='applied', applied_at=?, error_code=NULL, error_message=NULL, result_json=?, updated_at=?
                   WHERE device_id=? AND config_id=? AND version=?""",
                (
                    receipt.applied_at,
                    json.dumps({"already_applied": receipt.already_applied}, separators=(",", ":")),
                    now,
                    device_id,
                    receipt.config_id,
                    receipt.version,
                ),
            )
            connection.execute(
                "UPDATE devices SET current_config_version=?, updated_at=? WHERE device_id=?",
                (receipt.version, now, device_id),
            )
            return
        connection.execute(
            """UPDATE device_config_receipts
               SET status='failed', applied_at=NULL, error_code=?, error_message=?, result_json=?, updated_at=?
               WHERE device_id=? AND config_id=? AND version=?""",
            (
                receipt.error_code,
                receipt.error_message,
                json.dumps({"failed_at": receipt.failed_at, "code": receipt.error_code}, separators=(",", ":")),
                now,
                device_id,
                receipt.config_id,
                receipt.version,
            ),
        )

    async def _audit(self, request_id: str, device_id: str, result: str, details: dict[str, object]) -> None:
        await self.database.execute(
            """INSERT INTO audit_events (event_id, request_id, actor, action, target, result, details_json, occurred_at)
               VALUES (?, ?, 'local_operator', 'config.apply', ?, ?, ?, ?)""",
            (str(uuid4()), request_id, device_id, result, json.dumps(details, ensure_ascii=False, sort_keys=True), utc_iso()),
        )

    @staticmethod
    def _state_from_row(row: dict[str, Any]) -> DeviceConfigurationState:
        return DeviceConfigurationState(
            config_id=row["config_id"],
            version=row["version"],
            status=row["status"],
            request_id=row["request_id"],
            payload_sha256=row["payload_sha256"],
            issued_at=row["issued_at"],
            sent_at=row["sent_at"],
            applied_at=row["applied_at"],
            error_code=row["error_code"],
            error_message=row["error_message"],
        )
