"""Transport-neutral P1 device-session coordinator."""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from uuid import uuid4

from loguru import logger

from .agent_logs import AgentLogService, parse_log_batch
from .configuration import ConfigurationService, parse_config_applied, parse_config_apply_failed
from .database import Database
from .device_events import DeviceStateChanged, DeviceStateEvents
from .errors import AUTH_FAILED, VALIDATION_FAILED, ProtocolError
from .inventory import InventoryService, parse_inventory_report
from .protocol import Envelope, PROTOCOL_VERSION, utc_iso
from .tasking import TaskService


@dataclass(frozen=True, slots=True)
class Session:
    session_id: str
    device_id: str
    remote_address: str | None


class ControlCore:
    def __init__(
        self,
        database: Database,
        device_events: DeviceStateEvents | None = None,
        inventory_service: InventoryService | None = None,
        configuration_service: ConfigurationService | None = None,
        agent_log_service: AgentLogService | None = None,
        task_service: TaskService | None = None,
    ) -> None:
        self.database = database
        self.device_events = device_events or DeviceStateEvents()
        self.inventory_service = inventory_service or InventoryService(database)
        self.configuration_service = configuration_service or ConfigurationService(database)
        self.agent_log_service = agent_log_service or AgentLogService(database)
        self.task_service = task_service or TaskService(database)
        self._seen_message_ids: set[str] = set()
        self._seen_message_order: list[str] = []

    async def reconcile_after_gateway_restart(self) -> None:
        """Clear sessions that belonged to a previous gateway process."""
        logger.info("reconciling device sessions after gateway restart")
        now = utc_iso()
        affected_devices = await self.database.fetchall(
            "SELECT device_id, status, last_online_at FROM devices WHERE status IN ('online', 'busy', 'degraded')"
        )
        await self.database.execute(
            """UPDATE device_sessions
               SET disconnected_at=?, disconnect_reason='gateway_restarted', updated_at=?
               WHERE disconnected_at IS NULL""",
            (now, now),
        )
        await self.database.execute(
            """UPDATE devices SET status='offline', updated_at=?
               WHERE status IN ('online', 'busy', 'degraded')""",
            (now,),
        )
        for device in affected_devices:
            self._publish_device_state(device["device_id"], device["status"], "offline", device["last_online_at"], "gateway_restarted")
        await self.task_service.reconcile_after_gateway_restart()

    async def accept_hello(self, message: Envelope, remote_address: str | None) -> tuple[Session, Envelope]:
        if message.type != "agent.hello" or message.device_id is None:
            raise ProtocolError(AUTH_FAILED, "agent.hello requires a paired device_id")
        device = await self.database.fetchone("SELECT device_id, credential_hash, status FROM devices WHERE device_id=?", (message.device_id,))
        if device is None:
            raise ProtocolError(AUTH_FAILED, "device is not paired")
        if device["status"] == "recovery_required":
            raise ProtocolError(AUTH_FAILED, "device authorization was revoked; scan a new pairing code and request approval")
        credential = message.payload.get("device_credential")
        if not isinstance(credential, str) or not secrets.compare_digest(device["credential_hash"], self._credential_hash(credential)):
            raise ProtocolError(AUTH_FAILED, "device credential is invalid")
        session = Session(str(uuid4()), message.device_id, remote_address)
        now = utc_iso()
        await self.database.execute(
            """INSERT INTO device_sessions
               (session_id, device_id, connected_at, remote_address, agent_version, protocol_version, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (session.session_id, session.device_id, now, remote_address, message.payload.get("agent_version"), PROTOCOL_VERSION, now, now),
        )
        await self.database.execute(
            "UPDATE devices SET status='online', last_online_at=?, updated_at=? WHERE device_id=?",
            (now, now, session.device_id),
        )
        self._publish_device_state(session.device_id, device["status"], "online", now, "session_connected")
        await self.audit(message.request_id, "device", "session.connect", session.device_id, "accepted", {"session_id": session.session_id})
        logger.info("device session authenticated: device_id={}, session_id={}, remote_address={}", session.device_id, session.session_id, remote_address)
        return session, self._ack(message, {"session_id": session.session_id})

    async def receive(self, session: Session, message: Envelope) -> Envelope | None:
        logger.debug("processing device message: type={}, device_id={}, session_id={}", message.type, session.device_id, session.session_id)
        device = await self.database.fetchone("SELECT status, last_online_at FROM devices WHERE device_id=?", (session.device_id,))
        if device is None or device["status"] == "recovery_required":
            raise ProtocolError(AUTH_FAILED, "device authorization was revoked; scan a new pairing code and request approval")
        if message.message_id in self._seen_message_ids:
            logger.debug("duplicate device message acknowledged: message_id={}, device_id={}", message.message_id, session.device_id)
            return self._ack(message, {"duplicate": True})
        self._seen_message_ids.add(message.message_id)
        self._seen_message_order.append(message.message_id)
        if len(self._seen_message_order) > 10_000:
            self._seen_message_ids.discard(self._seen_message_order.pop(0))
        if message.device_id != session.device_id:
            raise ProtocolError(AUTH_FAILED, "message device_id does not match session")
        if message.type == "session.heartbeat":
            now = utc_iso()
            await self.database.execute(
                "UPDATE devices SET status='online', last_online_at=?, updated_at=? WHERE device_id=?",
                (now, now, session.device_id),
            )
            self._publish_device_state(session.device_id, device["status"], "online", now, "heartbeat")
            return self._ack(message, {"server_time": now})
        if message.type == "inventory.report":
            report = parse_inventory_report(message.payload)
            stored = await self.inventory_service.ingest(session.device_id, report)
            await self.audit(
                message.request_id,
                "device",
                "inventory.report",
                session.device_id,
                "accepted",
                {
                    "snapshot_id": stored.snapshot_id,
                    "content_hash": stored.content_hash,
                    "application_count": len(report.applications),
                    "applications_included": report.applications_included,
                    "application_changes": {
                        "added": stored.application_changes.added,
                        "removed": stored.application_changes.removed,
                        "changed": stored.application_changes.changed,
                    },
                },
            )
            logger.info("inventory report accepted: device_id={}, request_id={}, snapshot_id={}", session.device_id, message.request_id, stored.snapshot_id)
            self._publish_device_state(session.device_id, device["status"], device["status"], device["last_online_at"], "inventory_updated")
            return self._ack(message, {"snapshot_id": stored.snapshot_id, "content_hash": stored.content_hash})
        if message.type == "config.applied":
            receipt = parse_config_applied(message.payload)
            await self.configuration_service.record_applied(session.device_id, message.request_id, receipt)
            await self.audit(
                message.request_id,
                "device",
                "config.applied",
                session.device_id,
                "accepted",
                {"config_id": receipt.config_id, "version": receipt.version, "already_applied": receipt.already_applied},
            )
            self._publish_device_state(session.device_id, device["status"], device["status"], device["last_online_at"], "config_updated")
            return self._ack(message, {"config_id": receipt.config_id, "version": receipt.version})
        if message.type == "config.apply.failed":
            receipt = parse_config_apply_failed(message.payload)
            await self.configuration_service.record_failed(session.device_id, message.request_id, receipt)
            await self.audit(
                message.request_id,
                "device",
                "config.apply.failed",
                session.device_id,
                "failed",
                {"config_id": receipt.config_id, "version": receipt.version, "code": receipt.error_code},
            )
            self._publish_device_state(session.device_id, device["status"], device["status"], device["last_online_at"], "config_updated")
            return self._ack(message, {"config_id": receipt.config_id, "version": receipt.version})
        if message.type == "log.batch":
            entries = parse_log_batch(message.payload)
            stored = await self.agent_log_service.ingest(session.device_id, entries)
            await self.audit(
                message.request_id,
                "device",
                "log.batch",
                session.device_id,
                "accepted",
                {"accepted": stored.accepted, "duplicates": stored.duplicates},
            )
            logger.debug(
                "agent log batch accepted: device_id={}, request_id={}, accepted={}, duplicates={}",
                session.device_id,
                message.request_id,
                stored.accepted,
                stored.duplicates,
            )
            return self._ack(message, {"accepted": stored.accepted, "duplicates": stored.duplicates})
        if message.type == "task.accepted":
            execution = await self.task_service.record_accepted(session.device_id, message.request_id, message.payload)
            await self.audit(
                message.request_id, "device", "task.accepted", execution.execution_id, "accepted", {"task_id": execution.task_id}
            )
            return self._ack(message, {"task_id": execution.task_id, "execution_id": execution.execution_id})
        if message.type == "task.progress":
            execution = await self.task_service.record_progress(session.device_id, message.request_id, message.payload)
            await self.audit(
                message.request_id, "device", "task.progress", execution.execution_id, "accepted", {"status": execution.status}
            )
            return self._ack(message, {"task_id": execution.task_id, "execution_id": execution.execution_id, "status": execution.status})
        if message.type == "task.completed":
            execution = await self.task_service.record_completed(session.device_id, message.request_id, message.payload)
            await self.audit(
                message.request_id, "device", "task.completed", execution.execution_id, execution.status, {"task_id": execution.task_id}
            )
            return self._ack(message, {"task_id": execution.task_id, "execution_id": execution.execution_id, "status": execution.status})
        if message.type == "artifact.transfer.ack":
            execution = await self.task_service.record_artifact_transfer_ack(session.device_id, message.request_id, message.payload)
            await self.audit(
                message.request_id, "device", "artifact.transfer.ack", execution.execution_id, "accepted", {"task_id": execution.task_id}
            )
            return self._ack(message, {"task_id": execution.task_id, "execution_id": execution.execution_id, "status": execution.status})
        if message.type == "artifact.transfer.failed":
            execution = await self.task_service.record_artifact_transfer_failed(session.device_id, message.request_id, message.payload)
            await self.audit(
                message.request_id, "device", "artifact.transfer.failed", execution.execution_id, "failed", {"task_id": execution.task_id}
            )
            return self._ack(message, {"task_id": execution.task_id, "execution_id": execution.execution_id, "status": execution.status})
        raise ProtocolError(VALIDATION_FAILED, f"message type {message.type} is not valid after hello in P1")

    async def disconnect(self, session: Session, reason: str) -> None:
        now = utc_iso()
        await self.database.execute(
            "UPDATE device_sessions SET disconnected_at=?, disconnect_reason=?, updated_at=? WHERE session_id=?",
            (now, reason, now, session.session_id),
        )
        other_active_session = await self.database.fetchone(
            """SELECT session_id FROM device_sessions
               WHERE device_id=? AND disconnected_at IS NULL AND session_id != ? LIMIT 1""",
            (session.device_id, session.session_id),
        )
        if other_active_session is None:
            device = await self.database.fetchone("SELECT status, last_online_at FROM devices WHERE device_id=?", (session.device_id,))
            await self.database.execute(
                "UPDATE devices SET status='offline', updated_at=? WHERE device_id=? AND status != 'recovery_required'",
                (now, session.device_id),
            )
            if device is not None and device["status"] != "recovery_required":
                self._publish_device_state(session.device_id, device["status"], "offline", device["last_online_at"], reason)
        logger.info("device session disconnected: device_id={}, session_id={}, reason={}", session.device_id, session.session_id, reason)

    async def audit(self, request_id: str, actor: str, action: str, target: str, result: str, details: dict[str, object]) -> None:
        await self.database.execute(
            "INSERT INTO audit_events (event_id, request_id, actor, action, target, result, details_json, occurred_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (str(uuid4()), request_id, actor, action, target, result, json.dumps(details, ensure_ascii=False, sort_keys=True), utc_iso()),
        )

    @staticmethod
    def _ack(message: Envelope, payload: dict[str, object]) -> Envelope:
        return Envelope(PROTOCOL_VERSION, str(uuid4()), "session.ack", utc_iso(), message.request_id, payload, message.device_id)

    @staticmethod
    def _credential_hash(credential: str) -> str:
        import hashlib

        return hashlib.sha256(credential.encode("utf-8")).hexdigest()

    def _publish_device_state(
        self, device_id: str, previous_status: str | None, status: str, last_online_at: str | None, reason: str
    ) -> None:
        self.device_events.publish(DeviceStateChanged(device_id, previous_status, status, last_online_at, reason))
