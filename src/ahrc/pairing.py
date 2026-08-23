"""One-time, operator-approved pairing for M1 devices."""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol
from uuid import uuid4

from .database import Database
from .errors import AUTH_FAILED, DEVICE_OFFLINE, VALIDATION_FAILED, ProtocolError
from .protocol import utc_iso, utc_now

PAIRING_TTL = timedelta(minutes=5)
MAX_FAILURES = 5


class CredentialDeliverer(Protocol):
    async def deliver(self, pairing_id: str, provisioned: "ProvisionedDevice") -> bool: ...


@dataclass(frozen=True, slots=True)
class PairingOffer:
    pairing_id: str
    secret: str
    expires_at: str
    certificate_fingerprint: str
    control_plane_url: str


@dataclass(frozen=True, slots=True)
class ProvisionedDevice:
    """Credentials returned once over the approved pairing channel."""

    device_id: str
    device_credential: str


@dataclass(frozen=True, slots=True)
class PendingPairing:
    pairing_id: str
    expires_at: str
    public_key_fingerprint: str
    brand: str | None
    model: str | None
    capabilities: tuple[str, ...]


class PairingService:
    def __init__(self, database: Database, credential_deliverer: CredentialDeliverer | None = None) -> None:
        self.database = database
        self.credential_deliverer = credential_deliverer

    async def create_offer(self, control_plane_url: str, certificate_fingerprint: str) -> PairingOffer:
        if not control_plane_url.startswith("wss://"):
            raise ProtocolError(VALIDATION_FAILED, "control_plane_url must use wss")
        pairing_id = str(uuid4())
        secret = secrets.token_urlsafe(32)
        expires_at = utc_iso(utc_now() + PAIRING_TTL)
        now = utc_iso()
        await self.database.execute(
            """INSERT INTO pairing_sessions
               (pairing_id, secret_hash, expires_at, status, created_at, updated_at)
               VALUES (?, ?, ?, 'open', ?, ?)""",
            (pairing_id, self._secret_hash(secret), expires_at, now, now),
        )
        await self._audit("local_operator", "pairing.create", pairing_id, "created", {"expires_at": expires_at})
        return PairingOffer(pairing_id, secret, expires_at, certificate_fingerprint, control_plane_url)

    async def submit_request(
        self,
        pairing_id: str,
        secret: str,
        public_key: str,
        hardware_summary: dict[str, object],
        capabilities: list[str],
    ) -> None:
        session = await self.database.fetchone("SELECT * FROM pairing_sessions WHERE pairing_id = ?", (pairing_id,))
        if session is None:
            raise ProtocolError(AUTH_FAILED, "unknown pairing session")
        now = utc_now()
        if session["status"] != "open" or now >= self._parse_utc(session["expires_at"]):
            await self._reject(pairing_id, "expired")
            raise ProtocolError(AUTH_FAILED, "pairing session is not active")
        if not secrets.compare_digest(session["secret_hash"], self._secret_hash(secret)):
            failures = int(session["failure_count"]) + 1
            status = "failed" if failures >= MAX_FAILURES else "open"
            await self.database.execute(
                "UPDATE pairing_sessions SET failure_count=?, status=?, updated_at=? WHERE pairing_id=?",
                (failures, status, utc_iso(), pairing_id),
            )
            raise ProtocolError(AUTH_FAILED, "invalid pairing secret")
        if not isinstance(public_key, str) or not public_key.strip():
            raise ProtocolError(VALIDATION_FAILED, "public_key is required")
        if not all(isinstance(item, str) for item in capabilities):
            raise ProtocolError(VALIDATION_FAILED, "capabilities must be strings")
        pending = {
            "public_key_fingerprint": hashlib.sha256(public_key.encode("utf-8")).hexdigest(),
            "hardware_summary": hardware_summary,
            "capabilities": sorted(set(capabilities)),
        }
        await self.database.execute(
            "UPDATE pairing_sessions SET status='pending_approval', pending_device_json=?, updated_at=? WHERE pairing_id=?",
            (json.dumps(pending, ensure_ascii=False, sort_keys=True), utc_iso(), pairing_id),
        )
        await self._audit("device", "pairing.request", pairing_id, "pending_approval", {"capabilities": pending["capabilities"]})

    async def approve(self, pairing_id: str, device_name: str | None = None) -> ProvisionedDevice:
        session = await self.database.fetchone("SELECT * FROM pairing_sessions WHERE pairing_id = ?", (pairing_id,))
        if session is None or session["status"] != "pending_approval" or session["pending_device_json"] is None:
            raise ProtocolError(VALIDATION_FAILED, "pairing session is not awaiting approval")
        pending = json.loads(session["pending_device_json"])
        device_id = str(uuid4())
        device_credential = secrets.token_urlsafe(32)
        now = utc_iso()
        hardware = pending["hardware_summary"]
        await self.database.execute(
            """INSERT INTO devices
               (device_id, name, brand, model, status, public_key_fingerprint, credential_hash, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'offline', ?, ?, ?, ?)""",
            (device_id, device_name, hardware.get("brand"), hardware.get("model"), pending["public_key_fingerprint"], self._secret_hash(device_credential), now, now),
        )
        await self.database.execute(
            "UPDATE pairing_sessions SET status='approved', approved_device_id=?, updated_at=? WHERE pairing_id=?",
            (device_id, now, pairing_id),
        )
        provisioned = ProvisionedDevice(device_id, device_credential)
        if self.credential_deliverer is not None and not await self.credential_deliverer.deliver(pairing_id, provisioned):
            await self.database.execute("DELETE FROM devices WHERE device_id=?", (device_id,))
            await self.database.execute(
                "UPDATE pairing_sessions SET status='pending_approval', approved_device_id=NULL, updated_at=? WHERE pairing_id=?",
                (utc_iso(), pairing_id),
            )
            await self._audit("local_operator", "pairing.delivery", pairing_id, "failed", {"reason": "pairing_session_not_connected"})
            raise ProtocolError(DEVICE_OFFLINE, "Agent pairing connection is no longer active; wait for it to reconnect")
        await self._audit("local_operator", "pairing.approve", device_id, "approved", {"pairing_id": pairing_id})
        return provisioned

    async def list_pending(self) -> list[PendingPairing]:
        rows = await self.database.fetchall(
            """SELECT pairing_id, expires_at, pending_device_json
               FROM pairing_sessions WHERE status='pending_approval'
               ORDER BY updated_at ASC"""
        )
        result: list[PendingPairing] = []
        for row in rows:
            pending = json.loads(row["pending_device_json"])
            hardware = pending.get("hardware_summary", {})
            result.append(
                PendingPairing(
                    pairing_id=row["pairing_id"],
                    expires_at=row["expires_at"],
                    public_key_fingerprint=pending["public_key_fingerprint"],
                    brand=hardware.get("brand"),
                    model=hardware.get("model"),
                    capabilities=tuple(pending.get("capabilities", [])),
                )
            )
        return result

    async def reject(self, pairing_id: str) -> None:
        await self._reject(pairing_id, "rejected")
        await self._audit("local_operator", "pairing.reject", pairing_id, "rejected", {})

    async def _reject(self, pairing_id: str, status: str) -> None:
        await self.database.execute(
            "UPDATE pairing_sessions SET status=?, updated_at=? WHERE pairing_id=? AND status NOT IN ('approved', 'rejected')",
            (status, utc_iso(), pairing_id),
        )

    async def _audit(self, actor: str, action: str, target: str, result: str, details: dict[str, object]) -> None:
        await self.database.execute(
            """INSERT INTO audit_events
               (event_id, request_id, actor, action, target, result, details_json, occurred_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (str(uuid4()), str(uuid4()), actor, action, target, result, json.dumps(details, ensure_ascii=False, sort_keys=True), utc_iso()),
        )

    @staticmethod
    def _secret_hash(secret: str) -> str:
        return hashlib.sha256(secret.encode("utf-8")).hexdigest()

    @staticmethod
    def _parse_utc(value: str):
        from datetime import datetime

        return datetime.fromisoformat(value.replace("Z", "+00:00"))
