"""Version-1 JSON message envelope validation.

The envelope deliberately has no transport-specific fields: a LAN WebSocket
gateway can later be replaced by an internet control-plane gateway.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from .errors import PROTOCOL_UNSUPPORTED, VALIDATION_FAILED, ProtocolError

PROTOCOL_VERSION = 1
MAX_MESSAGE_BYTES = 256 * 1024

M1_MESSAGE_TYPES = frozenset(
    {
        "agent.hello",
        "pairing.request",
        "pairing.pending",
        "pairing.approved",
        "session.heartbeat",
        "session.ack",
        "task.dispatch",
        "task.cancel",
        "task.accepted",
        "task.progress",
        "task.completed",
        "artifact.transfer.start",
        "artifact.transfer.chunk",
        "artifact.transfer.complete",
        "artifact.transfer.ack",
        "artifact.transfer.failed",
        "inventory.collect",
        "inventory.report",
        "config.apply",
        "config.applied",
        "config.apply.failed",
        "log.batch",
        "error",
    }
)


def utc_now() -> datetime:
    return datetime.now(UTC)


def utc_iso(value: datetime | None = None) -> str:
    instant = (value or utc_now()).astimezone(UTC)
    return instant.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_uuid(value: object, field_name: str) -> str:
    if not isinstance(value, str):
        raise ProtocolError(VALIDATION_FAILED, f"{field_name} must be a UUID string")
    try:
        return str(UUID(value))
    except ValueError as exc:
        raise ProtocolError(VALIDATION_FAILED, f"{field_name} is not a UUID") from exc


def _parse_sent_at(value: object) -> str:
    return parse_utc_timestamp(value, "sent_at")


def parse_utc_timestamp(value: object, field_name: str) -> str:
    """Validate and canonicalize an ISO-8601 timestamp with a timezone."""
    if not isinstance(value, str):
        raise ProtocolError(VALIDATION_FAILED, f"{field_name} must be an ISO-8601 UTC string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ProtocolError(VALIDATION_FAILED, f"{field_name} is not ISO-8601") from exc
    if parsed.tzinfo is None:
        raise ProtocolError(VALIDATION_FAILED, f"{field_name} must include a timezone")
    return utc_iso(parsed)


@dataclass(frozen=True, slots=True)
class Envelope:
    protocol_version: int
    message_id: str
    type: str
    sent_at: str
    request_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    device_id: str | None = None

    @classmethod
    def from_json(cls, raw: str | bytes) -> "Envelope":
        encoded = raw.encode("utf-8") if isinstance(raw, str) else raw
        if len(encoded) > MAX_MESSAGE_BYTES:
            raise ProtocolError(VALIDATION_FAILED, "message exceeds 256 KiB")
        try:
            value = json.loads(encoded)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProtocolError(VALIDATION_FAILED, "message is not valid UTF-8 JSON") from exc
        if not isinstance(value, dict):
            raise ProtocolError(VALIDATION_FAILED, "message must be a JSON object")
        version = value.get("protocol_version")
        if version != PROTOCOL_VERSION:
            raise ProtocolError(PROTOCOL_UNSUPPORTED, f"protocol_version {version!r} is unsupported")
        message_type = value.get("type")
        if not isinstance(message_type, str) or message_type not in M1_MESSAGE_TYPES:
            raise ProtocolError(VALIDATION_FAILED, "unknown or invalid message type")
        payload = value.get("payload", {})
        if not isinstance(payload, dict):
            raise ProtocolError(VALIDATION_FAILED, "payload must be an object")
        device_id = value.get("device_id")
        if device_id is not None:
            device_id = _parse_uuid(device_id, "device_id")
        return cls(
            protocol_version=version,
            message_id=_parse_uuid(value.get("message_id"), "message_id"),
            type=message_type,
            sent_at=_parse_sent_at(value.get("sent_at")),
            request_id=_parse_uuid(value.get("request_id"), "request_id"),
            payload=payload,
            device_id=device_id,
        )

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, separators=(",", ":"), sort_keys=True)
