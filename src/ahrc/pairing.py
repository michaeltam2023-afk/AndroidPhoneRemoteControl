"""One-time, operator-approved pairing for M1 devices."""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol
from uuid import uuid4

from loguru import logger

from .database import Database
from .device_events import DeviceStateChanged, DeviceStateEvents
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
    existing_device_id: str | None = None
    existing_device_name: str | None = None

    @property
    def is_recovery(self) -> bool:
        return self.existing_device_id is not None


class PairingService:
    def __init__(
        self,
        database: Database,
        credential_deliverer: CredentialDeliverer | None = None,
        device_events: DeviceStateEvents | None = None,
    ) -> None:
        self.database = database
        self.credential_deliverer = credential_deliverer
        self.device_events = device_events or DeviceStateEvents()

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
        logger.info("pairing offer created: pairing_id={}, expires_at={}", pairing_id, expires_at)
        return PairingOffer(pairing_id, secret, expires_at, certificate_fingerprint, control_plane_url)

    async def submit_request(
        self,
        pairing_id: str,
        secret: str,
        public_key: str,
        hardware_summary: dict[str, object],
        capabilities: list[str],
    ) -> None:
        logger.info("pairing request received: pairing_id={}, capability_count={}", pairing_id, len(capabilities))
        session = await self.database.fetchone("SELECT * FROM pairing_sessions WHERE pairing_id = ?", (pairing_id,))
        if session is None:
            raise ProtocolError(AUTH_FAILED, "unknown pairing session")
        now = utc_now()
        if now >= self._parse_utc(session["expires_at"]):
            await self._reject(pairing_id, "expired")
            raise ProtocolError(AUTH_FAILED, "pairing session is not active")
        if session["status"] not in ("open", "pending_approval"):
            raise ProtocolError(AUTH_FAILED, "pairing session is not active")
        if not secrets.compare_digest(session["secret_hash"], self._secret_hash(secret)):
            failures = int(session["failure_count"]) + 1
            status = "failed" if failures >= MAX_FAILURES else session["status"]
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
        if session["status"] == "pending_approval":
            previous = json.loads(session["pending_device_json"] or "{}")
            if not secrets.compare_digest(previous.get("public_key_fingerprint", ""), pending["public_key_fingerprint"]):
                raise ProtocolError(AUTH_FAILED, "pairing session is already pending for another device")
        await self.database.execute(
            "UPDATE pairing_sessions SET status='pending_approval', pending_device_json=?, updated_at=? WHERE pairing_id=?",
            (json.dumps(pending, ensure_ascii=False, sort_keys=True), utc_iso(), pairing_id),
        )
        await self._audit(
            "device",
            "pairing.reconnect" if session["status"] == "pending_approval" else "pairing.request",
            pairing_id,
            "pending_approval",
            {"capabilities": pending["capabilities"]},
        )
        logger.info("pairing request is pending approval: pairing_id={}", pairing_id)

    async def approve(self, pairing_id: str, device_name: str | None = None) -> ProvisionedDevice:
        session = await self.database.fetchone("SELECT * FROM pairing_sessions WHERE pairing_id = ?", (pairing_id,))
        if session is None or session["status"] != "pending_approval" or session["pending_device_json"] is None:
            raise ProtocolError(VALIDATION_FAILED, "pairing session is not awaiting approval")
        if utc_now() >= self._parse_utc(session["expires_at"]):
            await self._reject(pairing_id, "expired")
            raise ProtocolError(AUTH_FAILED, "pairing session has expired")
        pending = json.loads(session["pending_device_json"])
        device_credential = secrets.token_urlsafe(32)
        now = utc_iso()
        hardware = pending["hardware_summary"]
        existing = await self.database.fetchone(
            "SELECT * FROM devices WHERE public_key_fingerprint=?",
            (pending["public_key_fingerprint"],),
        )
        is_recovery = existing is not None
        if existing is None:
            device_id = str(uuid4())
            await self.database.execute(
                """INSERT INTO devices
                   (device_id, name, brand, model, status, public_key_fingerprint, credential_hash, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'offline', ?, ?, ?, ?)""",
                (device_id, device_name, hardware.get("brand"), hardware.get("model"), pending["public_key_fingerprint"], self._secret_hash(device_credential), now, now),
            )
        else:
            device_id = existing["device_id"]
            await self.database.execute(
                """UPDATE devices
                   SET name=?, brand=?, model=?, status='offline', credential_hash=?, updated_at=?
                   WHERE device_id=?""",
                (
                    device_name if device_name is not None else existing["name"],
                    hardware.get("brand"),
                    hardware.get("model"),
                    self._secret_hash(device_credential),
                    now,
                    device_id,
                ),
            )
        await self.database.execute(
            "UPDATE pairing_sessions SET status='approved', approved_device_id=?, updated_at=? WHERE pairing_id=?",
            (device_id, now, pairing_id),
        )
        provisioned = ProvisionedDevice(device_id, device_credential)
        if self.credential_deliverer is not None and not await self.credential_deliverer.deliver(pairing_id, provisioned):
            if existing is None:
                await self.database.execute("DELETE FROM devices WHERE device_id=?", (device_id,))
            else:
                await self.database.execute(
                    """UPDATE devices SET name=?, brand=?, model=?, status=?, credential_hash=?, updated_at=?
                       WHERE device_id=?""",
                    (
                        existing["name"],
                        existing["brand"],
                        existing["model"],
                        existing["status"],
                        existing["credential_hash"],
                        utc_iso(),
                        device_id,
                    ),
                )
            await self.database.execute(
                "UPDATE pairing_sessions SET status='pending_approval', approved_device_id=NULL, updated_at=? WHERE pairing_id=?",
                (utc_iso(), pairing_id),
            )
            await self._audit("local_operator", "pairing.delivery", pairing_id, "failed", {"reason": "pairing_session_not_connected"})
            logger.warning("pairing approval rolled back because the connection is unavailable: pairing_id={}", pairing_id)
            raise ProtocolError(DEVICE_OFFLINE, "Agent pairing connection is no longer active; wait for it to reconnect")
        await self._audit(
            "local_operator",
            "pairing.recover" if is_recovery else "pairing.approve",
            device_id,
            "approved",
            {"pairing_id": pairing_id},
        )
        self._publish_device_state(
            device_id,
            existing["status"] if existing is not None else None,
            "offline",
            existing["last_online_at"] if existing is not None else None,
            "pairing_recovered" if is_recovery else "pairing_approved",
        )
        logger.info("pairing approved: pairing_id={}, device_id={}, recovery={}", pairing_id, device_id, is_recovery)
        return provisioned

    async def list_pending(self) -> list[PendingPairing]:
        rows = await self.database.fetchall(
            """SELECT pairing_id, expires_at, pending_device_json
               FROM pairing_sessions WHERE status='pending_approval'
               ORDER BY updated_at ASC"""
        )
        result: list[PendingPairing] = []
        for row in rows:
            if utc_now() >= self._parse_utc(row["expires_at"]):
                await self._reject(row["pairing_id"], "expired")
                continue
            pending = json.loads(row["pending_device_json"])
            hardware = pending.get("hardware_summary", {})
            existing = await self.database.fetchone(
                "SELECT device_id, name FROM devices WHERE public_key_fingerprint=?",
                (pending["public_key_fingerprint"],),
            )
            result.append(
                PendingPairing(
                    pairing_id=row["pairing_id"],
                    expires_at=row["expires_at"],
                    public_key_fingerprint=pending["public_key_fingerprint"],
                    brand=hardware.get("brand"),
                    model=hardware.get("model"),
                    capabilities=tuple(pending.get("capabilities", [])),
                    existing_device_id=existing["device_id"] if existing is not None else None,
                    existing_device_name=existing["name"] if existing is not None else None,
                )
            )
        return result

    async def revoke_device(self, device_id: str) -> None:
        """Invalidate a device credential while preserving its identity and history.

        A revoked device must scan a newly generated pairing code and receive
        local approval.  Re-approval of the same hardware key rotates the
        credential and restores this device row instead of creating another.
        """
        now = utc_iso()
        device = await self.database.fetchone("SELECT status, last_online_at FROM devices WHERE device_id=?", (device_id,))
        if device is None:
            raise ProtocolError(VALIDATION_FAILED, "device does not exist")
        changed = await self.database.execute(
            """UPDATE devices SET status='recovery_required', credential_hash=?, updated_at=?
               WHERE device_id=?""",
            (self._secret_hash(secrets.token_urlsafe(32)), now, device_id),
        )
        if changed == 0:  # pragma: no cover - guarded by the lookup above
            raise ProtocolError(VALIDATION_FAILED, "device does not exist")
        await self._audit("local_operator", "device.revoke", device_id, "recovery_required", {})
        self._publish_device_state(device_id, device["status"], "recovery_required", device["last_online_at"], "authorization_revoked")
        logger.info("device authorization revoked: device_id={}", device_id)

    async def reject(self, pairing_id: str) -> None:
        await self._reject(pairing_id, "rejected")
        await self._audit("local_operator", "pairing.reject", pairing_id, "rejected", {})
        logger.info("pairing rejected: pairing_id={}", pairing_id)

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

    def _publish_device_state(
        self, device_id: str, previous_status: str | None, status: str, last_online_at: str | None, reason: str
    ) -> None:
        self.device_events.publish(DeviceStateChanged(device_id, previous_status, status, last_online_at, reason))
