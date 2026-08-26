"""P3-B durable per-device task queue and lifecycle validation."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from .artifacts import ArtifactProvider
from .database import Database
from .errors import DEVICE_OFFLINE, VALIDATION_FAILED, ProtocolError
from .protocol import parse_utc_timestamp, utc_iso
from .task_events import TaskStateChanged, TaskStateEvents


TaskSender = Callable[["TaskExecution"], Awaitable[bool]]
ArtifactSender = Callable[["TaskExecution"], Awaitable[bool]]
TASK_KIND_APP_UNINSTALL = "app.uninstall"
TASK_KIND_APP_INSTALL = "app.install"
ACTIVE_STATUSES = frozenset({"dispatched", "accepted", "running", "awaiting_user_confirmation"})
TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled", "timed_out"})
PACKAGE_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+")
ERROR_CODE_RE = re.compile(r"[A-Z][A-Z0-9_]{2,63}")
ARCHIVE_METADATA_FIELDS = frozenset({"package_name", "version_name", "version_code", "certificate_sha256"})
ARCHIVE_METADATA_MISMATCHES = ARCHIVE_METADATA_FIELDS | {"archive_parse"}


@dataclass(frozen=True, slots=True)
class TaskExecution:
    execution_id: str
    task_id: str
    device_id: str
    request_id: str
    kind: str
    parameters: dict[str, Any]
    status: str
    idempotency_key: str
    timeout_seconds: int
    attempt_count: int
    dispatched_at: str | None = None
    accepted_at: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    result: dict[str, Any] | None = None

    def dispatch_payload(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "execution_id": self.execution_id,
            "kind": self.kind,
            "idempotency_key": self.idempotency_key,
            "timeout_seconds": self.timeout_seconds,
            "parameters": self.parameters,
        }


@dataclass(frozen=True, slots=True)
class TaskSummary:
    task_id: str
    kind: str
    status: str
    request_id: str
    parameters: dict[str, Any]
    timeout_seconds: int
    created_at: str
    total_count: int
    queued_count: int
    active_count: int
    succeeded_count: int
    failed_count: int
    cancelled_count: int


def parse_task_accepted(payload: dict[str, Any]) -> tuple[str, str, str, str]:
    return (
        _uuid(payload.get("task_id"), "task.accepted task_id"),
        _uuid(payload.get("execution_id"), "task.accepted execution_id"),
        _uuid(payload.get("idempotency_key"), "task.accepted idempotency_key"),
        parse_utc_timestamp(payload.get("accepted_at"), "task.accepted accepted_at"),
    )


def parse_task_progress(payload: dict[str, Any]) -> tuple[str, str, str, str, str | None]:
    task_id = _uuid(payload.get("task_id"), "task.progress task_id")
    execution_id = _uuid(payload.get("execution_id"), "task.progress execution_id")
    state = payload.get("state")
    if state not in {"running", "awaiting_user_confirmation"}:
        raise ProtocolError(VALIDATION_FAILED, "task.progress state is invalid")
    occurred_at = parse_utc_timestamp(payload.get("occurred_at"), "task.progress occurred_at")
    message = payload.get("message")
    if message is not None and (not isinstance(message, str) or len(message) > 1_024):
        raise ProtocolError(VALIDATION_FAILED, "task.progress message is invalid")
    return task_id, execution_id, state, occurred_at, message.strip() if isinstance(message, str) else None


def parse_task_completed(payload: dict[str, Any]) -> tuple[str, str, str, str, str | None, str | None, dict[str, Any]]:
    task_id = _uuid(payload.get("task_id"), "task.completed task_id")
    execution_id = _uuid(payload.get("execution_id"), "task.completed execution_id")
    status = payload.get("status")
    if status not in {"succeeded", "failed", "cancelled"}:
        raise ProtocolError(VALIDATION_FAILED, "task.completed status is invalid")
    completed_at = parse_utc_timestamp(payload.get("completed_at"), "task.completed completed_at")
    code = payload.get("error_code")
    message = payload.get("error_message")
    if status == "succeeded":
        if code is not None or message is not None:
            raise ProtocolError(VALIDATION_FAILED, "successful task.completed must not include an error")
    else:
        if not isinstance(code, str) or not ERROR_CODE_RE.fullmatch(code):
            raise ProtocolError(VALIDATION_FAILED, "task.completed error_code is invalid")
        if not isinstance(message, str) or not message.strip() or len(message) > 4_096:
            raise ProtocolError(VALIDATION_FAILED, "task.completed error_message is invalid")
        message = message.strip()
    result = payload.get("result", {})
    if not isinstance(result, dict):
        raise ProtocolError(VALIDATION_FAILED, "task.completed result must be an object")
    try:
        encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ProtocolError(VALIDATION_FAILED, "task.completed result must contain JSON values") from exc
    if len(encoded.encode("utf-8")) > 8 * 1024:
        raise ProtocolError(VALIDATION_FAILED, "task.completed result is too large")
    return task_id, execution_id, status, completed_at, code, message, result


def parse_artifact_transfer_ack(payload: dict[str, Any]) -> tuple[str, str, str, str, int, str]:
    """Validate the Agent receipt for a fully verified APK transfer."""
    task_id = _uuid(payload.get("task_id"), "artifact.transfer.ack task_id")
    execution_id = _uuid(payload.get("execution_id"), "artifact.transfer.ack execution_id")
    artifact_id = _uuid(payload.get("artifact_id"), "artifact.transfer.ack artifact_id")
    sha256 = _sha256(payload.get("sha256"), "artifact.transfer.ack sha256")
    size_bytes = _size_bytes(payload.get("size_bytes"), "artifact.transfer.ack size_bytes")
    received_at = parse_utc_timestamp(payload.get("received_at"), "artifact.transfer.ack received_at")
    return task_id, execution_id, artifact_id, sha256, size_bytes, received_at


def parse_artifact_transfer_failed(payload: dict[str, Any]) -> tuple[str, str, str, str, str, str, dict[str, Any] | None]:
    """Validate a structured transfer error without accepting APK content."""
    task_id = _uuid(payload.get("task_id"), "artifact.transfer.failed task_id")
    execution_id = _uuid(payload.get("execution_id"), "artifact.transfer.failed execution_id")
    artifact_id = _uuid(payload.get("artifact_id"), "artifact.transfer.failed artifact_id")
    code = payload.get("error_code")
    message = payload.get("error_message")
    if not isinstance(code, str) or not ERROR_CODE_RE.fullmatch(code):
        raise ProtocolError(VALIDATION_FAILED, "artifact.transfer.failed error_code is invalid")
    if not isinstance(message, str) or not message.strip() or len(message) > 4_096:
        raise ProtocolError(VALIDATION_FAILED, "artifact.transfer.failed error_message is invalid")
    failed_at = parse_utc_timestamp(payload.get("failed_at"), "artifact.transfer.failed failed_at")
    metadata_verification = _parse_archive_metadata_verification(payload.get("metadata_verification"))
    return task_id, execution_id, artifact_id, code, message.strip(), failed_at, metadata_verification


def _parse_archive_metadata_verification(value: object) -> dict[str, Any] | None:
    """Validate optional, non-sensitive diagnostics from Agent archive parsing."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"expected", "actual", "mismatches"}:
        raise ProtocolError(VALIDATION_FAILED, "artifact.transfer.failed metadata_verification is invalid")
    expected = value["expected"]
    actual = value["actual"]
    mismatches = value["mismatches"]
    if not isinstance(expected, dict) or set(expected) != ARCHIVE_METADATA_FIELDS:
        raise ProtocolError(VALIDATION_FAILED, "artifact.transfer.failed expected APK metadata is invalid")
    if not isinstance(actual, dict) or not set(actual).issubset(ARCHIVE_METADATA_FIELDS):
        raise ProtocolError(VALIDATION_FAILED, "artifact.transfer.failed actual APK metadata is invalid")
    if not isinstance(mismatches, list) or not mismatches or len(mismatches) > len(ARCHIVE_METADATA_MISMATCHES):
        raise ProtocolError(VALIDATION_FAILED, "artifact.transfer.failed metadata mismatches are invalid")
    if any(not isinstance(item, str) or item not in ARCHIVE_METADATA_MISMATCHES for item in mismatches) or len(set(mismatches)) != len(mismatches):
        raise ProtocolError(VALIDATION_FAILED, "artifact.transfer.failed metadata mismatches are invalid")

    def package_name(metadata: dict[str, Any], key: str, required: bool) -> str | None:
        item = metadata.get(key)
        if item is None and not required:
            return None
        return _package_name(item)

    def version_name(metadata: dict[str, Any], key: str, required: bool) -> str | None:
        item = metadata.get(key)
        if item is None and not required:
            return None
        if not isinstance(item, str) or not item.strip() or len(item) > 255:
            raise ProtocolError(VALIDATION_FAILED, "artifact.transfer.failed APK version_name is invalid")
        return item

    def version_code(metadata: dict[str, Any], key: str, required: bool) -> int | None:
        item = metadata.get(key)
        if item is None and not required:
            return None
        if isinstance(item, bool) or not isinstance(item, int) or not 0 <= item <= 2**63 - 1:
            raise ProtocolError(VALIDATION_FAILED, "artifact.transfer.failed APK version_code is invalid")
        return item

    def certificates(metadata: dict[str, Any], key: str, required: bool) -> str | list[str] | None:
        item = metadata.get(key)
        if item is None and not required:
            return None
        if required:
            return _sha256(item, "artifact.transfer.failed expected certificate_sha256")
        if not isinstance(item, list) or len(item) > 10:
            raise ProtocolError(VALIDATION_FAILED, "artifact.transfer.failed actual certificate_sha256 is invalid")
        values = [_sha256(entry, "artifact.transfer.failed actual certificate_sha256") for entry in item]
        if len(values) != len(set(values)):
            raise ProtocolError(VALIDATION_FAILED, "artifact.transfer.failed actual certificate_sha256 is invalid")
        return values

    return {
        "expected": {
            "package_name": package_name(expected, "package_name", True),
            "version_name": version_name(expected, "version_name", True),
            "version_code": version_code(expected, "version_code", True),
            "certificate_sha256": certificates(expected, "certificate_sha256", True),
        },
        "actual": {
            key: value
            for key, value in (
                ("package_name", package_name(actual, "package_name", False)),
                ("version_name", version_name(actual, "version_name", False)),
                ("version_code", version_code(actual, "version_code", False)),
                ("certificate_sha256", certificates(actual, "certificate_sha256", False)),
            )
            if value is not None
        },
        "mismatches": mismatches,
    }


class TaskService:
    """Serializes durable task creation, dispatch and Agent lifecycle reports."""

    def __init__(
        self,
        database: Database,
        sender: TaskSender | None = None,
        artifact_provider: ArtifactProvider | None = None,
        artifact_sender: ArtifactSender | None = None,
        events: TaskStateEvents | None = None,
        global_concurrency: int = 3,
    ) -> None:
        if not 1 <= global_concurrency <= 10:
            raise ValueError("global_concurrency must be between 1 and 10")
        self.database = database
        self.sender = sender
        self.artifact_provider = artifact_provider
        self.artifact_sender = artifact_sender
        self.events = events or TaskStateEvents()
        self.global_concurrency = global_concurrency
        self._dispatch_lock = asyncio.Lock()

    def set_sender(self, sender: TaskSender) -> None:
        self.sender = sender

    def set_artifact_provider(self, provider: ArtifactProvider) -> None:
        self.artifact_provider = provider

    def set_artifact_sender(self, sender: ArtifactSender) -> None:
        self.artifact_sender = sender

    async def reconcile_after_gateway_restart(self) -> None:
        """Return unacknowledged dispatches to the durable queue after a PC restart."""
        changed = await self.database.transaction(self._requeue_unacknowledged_dispatches)
        for task_id, execution_id in changed:
            self.events.publish(TaskStateChanged(task_id, execution_id, "queued", "gateway_restarted"))

    async def create_app_uninstall(self, device_ids: Sequence[str], package_name: str, timeout_seconds: int = 600) -> TaskSummary:
        targets = _device_ids(device_ids)
        safe_package = _package_name(package_name)
        if not 30 <= timeout_seconds <= 3_600:
            raise ProtocolError(VALIDATION_FAILED, "task timeout_seconds must be between 30 and 3600")
        task_id = str(uuid4())
        request_id = str(uuid4())
        now = utc_iso()
        summary = await self.database.transaction(
            lambda connection: self._create_uninstall(connection, task_id, request_id, targets, safe_package, timeout_seconds, now)
        )
        await self._audit(request_id, "task.create", task_id, "accepted", {"kind": TASK_KIND_APP_UNINSTALL, "target_count": len(targets)})
        self.events.publish(TaskStateChanged(task_id, None, "queued", "created"))
        await self.dispatch_available()
        return await self.get_summary(task_id) or summary

    async def create_app_install(self, device_ids: Sequence[str], artifact_id: str, timeout_seconds: int = 600) -> TaskSummary:
        """Create an install task from one ready, content-addressed APK artifact.

        The operator supplies only the artifact identifier.  All package and
        integrity fields are read from P3-A's trusted record so a GUI value can
        never silently diverge from the bytes delivered to an Agent.
        """
        targets = _device_ids(device_ids)
        safe_artifact_id = _uuid(artifact_id, "artifact_id")
        if not 30 <= timeout_seconds <= 3_600:
            raise ProtocolError(VALIDATION_FAILED, "task timeout_seconds must be between 30 and 3600")
        if self.artifact_provider is None:
            raise ProtocolError(VALIDATION_FAILED, "APK artifact delivery is not configured")
        artifact = await self.artifact_provider.get(safe_artifact_id)
        if artifact is None or artifact.artifact_type != "apk" or artifact.status != "ready":
            raise ProtocolError(VALIDATION_FAILED, "APK artifact does not exist or is not ready")
        parameters = _install_parameters_from_artifact(artifact)
        task_id = str(uuid4())
        request_id = str(uuid4())
        now = utc_iso()
        summary = await self.database.transaction(
            lambda connection: self._create_install(connection, task_id, request_id, targets, parameters, timeout_seconds, now)
        )
        await self._audit(
            request_id,
            "task.create",
            task_id,
            "accepted",
            {"kind": TASK_KIND_APP_INSTALL, "target_count": len(targets), "artifact_id": safe_artifact_id, "sha256": parameters["sha256"]},
        )
        self.events.publish(TaskStateChanged(task_id, None, "queued", "created"))
        await self.dispatch_available()
        return await self.get_summary(task_id) or summary

    async def dispatch_available(self) -> None:
        """Fill available global slots while never dispatching two tasks to one device."""
        if self.sender is None:
            return
        async with self._dispatch_lock:
            # A database status may briefly still say ``online`` after its WSS
            # session vanished.  Do not let that one stale device either starve
            # other ready devices or cause an endless claim/defer loop.
            deferred_device_ids: set[str] = set()
            while True:
                execution = await self.database.transaction(
                    lambda connection: self._claim_next_execution(connection, deferred_device_ids)
                )
                if execution is None:
                    return
                sent = await self.sender(execution)
                if not sent:
                    await self.database.transaction(lambda connection: self._defer_execution(connection, execution.execution_id))
                    self.events.publish(TaskStateChanged(execution.task_id, execution.execution_id, "queued", DEVICE_OFFLINE))
                    deferred_device_ids.add(execution.device_id)
                    continue
                self.events.publish(TaskStateChanged(execution.task_id, execution.execution_id, "dispatched", "sent"))

    async def record_accepted(self, device_id: str, request_id: str, payload: dict[str, Any]) -> TaskExecution:
        task_id, execution_id, idempotency_key, accepted_at = parse_task_accepted(payload)
        execution = await self.database.transaction(
            lambda connection: self._record_accepted(connection, device_id, request_id, task_id, execution_id, idempotency_key, accepted_at)
        )
        self.events.publish(TaskStateChanged(task_id, execution_id, execution.status, "accepted"))
        # A delivery starts only after the Agent has persisted and acknowledged
        # its execution identity.  This also makes reconnect replay safe: a
        # repeated accepted receipt restarts a deterministic transfer rather
        # than relying on an interrupted in-memory byte stream.
        if execution.kind == TASK_KIND_APP_INSTALL and execution.status not in TERMINAL_STATUSES and self.artifact_sender is not None:
            delivered = await self.artifact_sender(execution)
            self.events.publish(
                TaskStateChanged(task_id, execution_id, execution.status, "artifact_delivery_sent" if delivered else "artifact_delivery_deferred")
            )
        return execution

    async def record_progress(self, device_id: str, request_id: str, payload: dict[str, Any]) -> TaskExecution:
        task_id, execution_id, state, occurred_at, message = parse_task_progress(payload)
        execution = await self.database.transaction(
            lambda connection: self._record_progress(connection, device_id, request_id, task_id, execution_id, state, occurred_at, message)
        )
        # A delayed progress packet after a terminal receipt is harmless, but
        # must not make the GUI appear to roll a completed task backward.
        self.events.publish(TaskStateChanged(task_id, execution_id, execution.status, "progress"))
        return execution

    async def record_completed(self, device_id: str, request_id: str, payload: dict[str, Any]) -> TaskExecution:
        task_id, execution_id, status, completed_at, code, message, result = parse_task_completed(payload)
        execution = await self.database.transaction(
            lambda connection: self._record_completed(connection, device_id, request_id, task_id, execution_id, status, completed_at, code, message, result)
        )
        self.events.publish(TaskStateChanged(task_id, execution_id, status, "completed"))
        await self.dispatch_available()
        return execution

    async def record_artifact_transfer_ack(self, device_id: str, request_id: str, payload: dict[str, Any]) -> TaskExecution:
        task_id, execution_id, artifact_id, sha256, size_bytes, received_at = parse_artifact_transfer_ack(payload)
        execution = await self.database.transaction(
            lambda connection: self._record_artifact_transfer_event(
                connection, device_id, request_id, task_id, execution_id, artifact_id, received_at,
                "artifact_transfer_verified", "INFO", {"sha256": sha256, "size_bytes": size_bytes},
            )
        )
        self.events.publish(TaskStateChanged(task_id, execution_id, execution.status, "artifact_transfer_verified"))
        return execution

    async def record_artifact_transfer_failed(self, device_id: str, request_id: str, payload: dict[str, Any]) -> TaskExecution:
        task_id, execution_id, artifact_id, code, message, failed_at, metadata_verification = parse_artifact_transfer_failed(payload)
        content = {"error_code": code, "error_message": message}
        if metadata_verification is not None:
            content["metadata_verification"] = metadata_verification
        execution = await self.database.transaction(
            lambda connection: self._record_artifact_transfer_event(
                connection, device_id, request_id, task_id, execution_id, artifact_id, failed_at,
                "artifact_transfer_failed", "WARNING", content,
            )
        )
        self.events.publish(TaskStateChanged(task_id, execution_id, execution.status, "artifact_transfer_failed"))
        return execution

    async def list_summaries(self, limit: int = 200) -> list[TaskSummary]:
        rows = await self.database.fetchall(_SUMMARY_SQL + " GROUP BY t.task_id ORDER BY t.created_at DESC LIMIT ?", (max(1, min(limit, 1_000)),))
        return [self._summary_from_row(row) for row in rows]

    async def get_summary(self, task_id: str) -> TaskSummary | None:
        row = await self.database.fetchone(_SUMMARY_SQL + " WHERE t.task_id=? GROUP BY t.task_id", (task_id,))
        return self._summary_from_row(row) if row is not None else None

    async def execution_details(self, task_id: str) -> list[TaskExecution]:
        rows = await self.database.fetchall(
            _EXECUTION_SELECT + " WHERE e.task_id=? ORDER BY e.created_at", (task_id,)
        )
        return [self._execution_from_row(row) for row in rows]

    def _create_uninstall(
        self, connection: sqlite3.Connection, task_id: str, request_id: str, device_ids: list[str], package_name: str, timeout_seconds: int, now: str
    ) -> TaskSummary:
        found = connection.execute(
            f"SELECT device_id FROM devices WHERE device_id IN ({','.join('?' for _ in device_ids)})", device_ids
        ).fetchall()
        if len(found) != len(device_ids):
            raise ProtocolError(VALIDATION_FAILED, "one or more task target devices do not exist")
        parameters = {"package_name": package_name}
        connection.execute(
            """INSERT INTO tasks
               (task_id, organization_id, kind, parameters_json, request_id, status, timeout_seconds, max_attempts, created_by, created_at, updated_at)
               VALUES (?, NULL, ?, ?, ?, 'queued', ?, 1, 'local_operator', ?, ?)""",
            (task_id, TASK_KIND_APP_UNINSTALL, json.dumps(parameters, separators=(",", ":")), request_id, timeout_seconds, now, now),
        )
        for device_id in device_ids:
            execution_id = str(uuid4())
            idempotency_key = str(uuid4())
            connection.execute(
                """INSERT INTO task_executions
                   (execution_id, task_id, device_id, status, idempotency_key, attempt_count, dispatched_at,
                    accepted_at, started_at, finished_at, error_code, error_message, result_json, created_at, updated_at)
                   VALUES (?, ?, ?, 'queued', ?, 0, NULL, NULL, NULL, NULL, NULL, NULL, '{}', ?, ?)""",
                (execution_id, task_id, device_id, idempotency_key, now, now),
            )
            self._append_event(connection, execution_id, now, "INFO", "queued", {"package_name": package_name})
        return TaskSummary(task_id, TASK_KIND_APP_UNINSTALL, "queued", request_id, parameters, timeout_seconds, now, len(device_ids), len(device_ids), 0, 0, 0, 0)

    def _create_install(
        self, connection: sqlite3.Connection, task_id: str, request_id: str, device_ids: list[str], parameters: dict[str, Any], timeout_seconds: int, now: str
    ) -> TaskSummary:
        found = connection.execute(
            f"SELECT device_id FROM devices WHERE device_id IN ({','.join('?' for _ in device_ids)})", device_ids
        ).fetchall()
        if len(found) != len(device_ids):
            raise ProtocolError(VALIDATION_FAILED, "one or more task target devices do not exist")
        connection.execute(
            """INSERT INTO tasks
               (task_id, organization_id, kind, parameters_json, request_id, status, timeout_seconds, max_attempts, created_by, created_at, updated_at)
               VALUES (?, NULL, ?, ?, ?, 'queued', ?, 1, 'local_operator', ?, ?)""",
            (task_id, TASK_KIND_APP_INSTALL, json.dumps(parameters, separators=(",", ":")), request_id, timeout_seconds, now, now),
        )
        for device_id in device_ids:
            execution_id = str(uuid4())
            idempotency_key = str(uuid4())
            connection.execute(
                """INSERT INTO task_executions
                   (execution_id, task_id, device_id, status, idempotency_key, attempt_count, dispatched_at,
                    accepted_at, started_at, finished_at, error_code, error_message, result_json, created_at, updated_at)
                   VALUES (?, ?, ?, 'queued', ?, 0, NULL, NULL, NULL, NULL, NULL, NULL, '{}', ?, ?)""",
                (execution_id, task_id, device_id, idempotency_key, now, now),
            )
            self._append_event(
                connection, execution_id, now, "INFO", "queued",
                {"artifact_id": parameters["artifact_id"], "package_name": parameters["package_name"], "sha256": parameters["sha256"]},
            )
        return TaskSummary(task_id, TASK_KIND_APP_INSTALL, "queued", request_id, parameters, timeout_seconds, now, len(device_ids), len(device_ids), 0, 0, 0, 0)

    def _requeue_unacknowledged_dispatches(self, connection: sqlite3.Connection) -> list[tuple[str, str]]:
        rows = connection.execute("SELECT task_id, execution_id FROM task_executions WHERE status='dispatched'").fetchall()
        if not rows:
            return []
        now = utc_iso()
        for row in rows:
            connection.execute(
                "UPDATE task_executions SET status='queued', dispatched_at=NULL, updated_at=? WHERE execution_id=?",
                (now, row["execution_id"]),
            )
            self._append_event(connection, row["execution_id"], now, "WARNING", "requeued_after_gateway_restart", {})
        for task_id in {row["task_id"] for row in rows}:
            self._recompute_task_status(connection, task_id, now)
        return [(row["task_id"], row["execution_id"]) for row in rows]

    def _claim_next_execution(self, connection: sqlite3.Connection, deferred_device_ids: set[str]) -> TaskExecution | None:
        active = connection.execute(
            f"SELECT COUNT(*) AS count FROM task_executions WHERE status IN ({','.join('?' for _ in ACTIVE_STATUSES)})", tuple(ACTIVE_STATUSES)
        ).fetchone()["count"]
        if active >= self.global_concurrency:
            return None
        deferred_sql = ""
        deferred_parameters: tuple[str, ...] = ()
        if deferred_device_ids:
            deferred_sql = f" AND e.device_id NOT IN ({','.join('?' for _ in deferred_device_ids)})"
            deferred_parameters = tuple(sorted(deferred_device_ids))
        row = connection.execute(
            _EXECUTION_SELECT
            + f""" WHERE e.status='queued' AND EXISTS (
                    SELECT 1 FROM devices target WHERE target.device_id=e.device_id AND target.status='online'
                ) AND NOT EXISTS (
                    SELECT 1 FROM task_executions other
                    WHERE other.device_id=e.device_id AND other.status IN ({','.join('?' for _ in ACTIVE_STATUSES)})
                ){deferred_sql} ORDER BY t.created_at, e.created_at LIMIT 1""",
            tuple(ACTIVE_STATUSES) + deferred_parameters,
        ).fetchone()
        if row is None:
            return None
        now = utc_iso()
        connection.execute(
            """UPDATE task_executions SET status='dispatched', attempt_count=attempt_count+1, dispatched_at=?, updated_at=?
               WHERE execution_id=? AND status='queued'""",
            (now, now, row["execution_id"]),
        )
        connection.execute("UPDATE tasks SET status='dispatched', updated_at=? WHERE task_id=?", (now, row["task_id"]))
        self._append_event(connection, row["execution_id"], now, "INFO", "dispatched", {})
        updated = dict(row)
        updated.update(status="dispatched", dispatched_at=now, attempt_count=int(row["attempt_count"]) + 1)
        return self._execution_from_row(updated)

    def _defer_execution(self, connection: sqlite3.Connection, execution_id: str) -> None:
        row = connection.execute("SELECT task_id FROM task_executions WHERE execution_id=?", (execution_id,)).fetchone()
        if row is None:
            return
        now = utc_iso()
        connection.execute(
            "UPDATE task_executions SET status='queued', dispatched_at=NULL, updated_at=? WHERE execution_id=? AND status='dispatched'",
            (now, execution_id),
        )
        connection.execute("UPDATE tasks SET status='queued', updated_at=? WHERE task_id=?", (now, row["task_id"]))
        self._append_event(connection, execution_id, now, "WARNING", "delivery_deferred", {"code": DEVICE_OFFLINE})

    def _record_accepted(
        self, connection: sqlite3.Connection, device_id: str, request_id: str, task_id: str, execution_id: str, idempotency_key: str, accepted_at: str
    ) -> TaskExecution:
        execution = self._require_execution(connection, device_id, request_id, task_id, execution_id)
        if execution.idempotency_key != idempotency_key:
            raise ProtocolError(VALIDATION_FAILED, "task.accepted idempotency_key does not match the dispatched execution")
        if execution.status in TERMINAL_STATUSES:
            return execution
        if execution.status not in {"dispatched", "accepted", "running", "awaiting_user_confirmation"}:
            raise ProtocolError(VALIDATION_FAILED, "task.accepted has an invalid execution state")
        if execution.status == "dispatched":
            now = utc_iso()
            connection.execute(
                "UPDATE task_executions SET status='accepted', accepted_at=COALESCE(accepted_at, ?), updated_at=? WHERE execution_id=?",
                (accepted_at, now, execution_id),
            )
            connection.execute("UPDATE tasks SET status='accepted', updated_at=? WHERE task_id=?", (now, task_id))
            self._append_event(connection, execution_id, accepted_at, "INFO", "accepted", {})
            return self._require_execution(connection, device_id, request_id, task_id, execution_id)
        return execution

    def _record_progress(
        self, connection: sqlite3.Connection, device_id: str, request_id: str, task_id: str, execution_id: str, state: str, occurred_at: str, message: str | None
    ) -> TaskExecution:
        execution = self._require_execution(connection, device_id, request_id, task_id, execution_id)
        if execution.status in TERMINAL_STATUSES:
            return execution
        if execution.status not in {"dispatched", "accepted", "running", "awaiting_user_confirmation"}:
            raise ProtocolError(VALIDATION_FAILED, "task.progress has an invalid execution state")
        if execution.status != state:
            now = utc_iso()
            connection.execute(
                """UPDATE task_executions SET status=?, started_at=CASE WHEN ?='running' THEN COALESCE(started_at, ?) ELSE started_at END,
                   updated_at=? WHERE execution_id=?""",
                (state, state, occurred_at, now, execution_id),
            )
            connection.execute("UPDATE tasks SET status=?, updated_at=? WHERE task_id=?", (state, now, task_id))
            self._append_event(connection, execution_id, occurred_at, "INFO", state, {"message": message} if message else {})
        return self._require_execution(connection, device_id, request_id, task_id, execution_id)

    def _record_completed(
        self, connection: sqlite3.Connection, device_id: str, request_id: str, task_id: str, execution_id: str,
        status: str, completed_at: str, error_code: str | None, error_message: str | None, result: dict[str, Any],
    ) -> TaskExecution:
        execution = self._require_execution(connection, device_id, request_id, task_id, execution_id)
        if execution.status in TERMINAL_STATUSES:
            if execution.status != status:
                raise ProtocolError(VALIDATION_FAILED, "task.completed conflicts with the recorded terminal state")
            return execution
        if execution.status not in ACTIVE_STATUSES:
            raise ProtocolError(VALIDATION_FAILED, "task.completed has an invalid execution state")
        now = utc_iso()
        connection.execute(
            """UPDATE task_executions SET status=?, finished_at=?, error_code=?, error_message=?, result_json=?, updated_at=?
               WHERE execution_id=?""",
            (status, completed_at, error_code, error_message, json.dumps(result, ensure_ascii=False, separators=(",", ":")), now, execution_id),
        )
        self._append_event(
            connection, execution_id, completed_at, "INFO" if status == "succeeded" else "WARNING", "completed",
            {"status": status, "error_code": error_code, "result": result},
        )
        self._recompute_task_status(connection, task_id, now)
        return self._require_execution(connection, device_id, request_id, task_id, execution_id)

    def _record_artifact_transfer_event(
        self, connection: sqlite3.Connection, device_id: str, request_id: str, task_id: str, execution_id: str,
        artifact_id: str, occurred_at: str, event_type: str, level: str, content: dict[str, Any],
    ) -> TaskExecution:
        execution = self._require_execution(connection, device_id, request_id, task_id, execution_id)
        if execution.kind != TASK_KIND_APP_INSTALL or execution.parameters.get("artifact_id") != artifact_id:
            raise ProtocolError(VALIDATION_FAILED, "artifact transfer message does not match an install execution")
        diagnostics = content.get("metadata_verification")
        if diagnostics is not None:
            expected = {
                field: execution.parameters.get(field)
                for field in ARCHIVE_METADATA_FIELDS
            }
            if diagnostics["expected"] != expected:
                raise ProtocolError(VALIDATION_FAILED, "archive metadata diagnostics do not match the accepted install task")
        self._append_event(connection, execution_id, occurred_at, level, event_type, content)
        return execution

    def _require_execution(self, connection: sqlite3.Connection, device_id: str, request_id: str, task_id: str, execution_id: str) -> TaskExecution:
        row = connection.execute(_EXECUTION_SELECT + " WHERE e.execution_id=?", (execution_id,)).fetchone()
        if row is None or row["task_id"] != task_id or row["device_id"] != device_id or row["request_id"] != request_id:
            raise ProtocolError(VALIDATION_FAILED, "task lifecycle message does not match a dispatched execution")
        return self._execution_from_row(dict(row))

    def _recompute_task_status(self, connection: sqlite3.Connection, task_id: str, now: str) -> None:
        rows = connection.execute("SELECT status FROM task_executions WHERE task_id=?", (task_id,)).fetchall()
        statuses = [row["status"] for row in rows]
        if statuses and all(status in TERMINAL_STATUSES for status in statuses):
            status = "succeeded" if all(item == "succeeded" for item in statuses) else ("failed" if {"failed", "timed_out"}.intersection(statuses) else "cancelled")
        elif "awaiting_user_confirmation" in statuses:
            status = "awaiting_user_confirmation"
        elif "running" in statuses:
            status = "running"
        elif "accepted" in statuses:
            status = "accepted"
        elif "dispatched" in statuses:
            status = "dispatched"
        else:
            status = "queued"
        connection.execute("UPDATE tasks SET status=?, updated_at=? WHERE task_id=?", (status, now, task_id))

    @staticmethod
    def _append_event(connection: sqlite3.Connection, execution_id: str, occurred_at: str, level: str, event_type: str, content: dict[str, Any]) -> None:
        sequence = connection.execute("SELECT COALESCE(MAX(sequence), 0) + 1 AS sequence FROM task_events WHERE execution_id=?", (execution_id,)).fetchone()["sequence"]
        connection.execute(
            """INSERT INTO task_events (event_id, execution_id, sequence, occurred_at, level, event_type, content_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (str(uuid4()), execution_id, sequence, occurred_at, level, event_type, json.dumps(content, ensure_ascii=False, separators=(",", ":")), utc_iso()),
        )

    async def _audit(self, request_id: str, action: str, target: str, result: str, details: dict[str, Any]) -> None:
        await self.database.execute(
            """INSERT INTO audit_events (event_id, request_id, actor, action, target, result, details_json, occurred_at)
               VALUES (?, ?, 'local_operator', ?, ?, ?, ?, ?)""",
            (str(uuid4()), request_id, action, target, result, json.dumps(details, ensure_ascii=False, separators=(",", ":")), utc_iso()),
        )

    @staticmethod
    def _execution_from_row(row: dict[str, Any]) -> TaskExecution:
        return TaskExecution(
            execution_id=row["execution_id"], task_id=row["task_id"], device_id=row["device_id"], request_id=row["request_id"],
            kind=row["kind"], parameters=json.loads(row["parameters_json"]), status=row["status"],
            idempotency_key=row["idempotency_key"], timeout_seconds=row["timeout_seconds"], attempt_count=row["attempt_count"],
            dispatched_at=row["dispatched_at"], accepted_at=row["accepted_at"], started_at=row["started_at"],
            finished_at=row["finished_at"], error_code=row["error_code"], error_message=row["error_message"],
            result=json.loads(row["result_json"]),
        )

    @staticmethod
    def _summary_from_row(row: dict[str, Any]) -> TaskSummary:
        return TaskSummary(
            task_id=row["task_id"], kind=row["kind"], status=row["status"], request_id=row["request_id"],
            parameters=json.loads(row["parameters_json"]), timeout_seconds=row["timeout_seconds"], created_at=row["created_at"],
            total_count=row["total_count"], queued_count=row["queued_count"], active_count=row["active_count"],
            succeeded_count=row["succeeded_count"], failed_count=row["failed_count"], cancelled_count=row["cancelled_count"],
        )


def _uuid(value: object, field_name: str) -> str:
    if not isinstance(value, str):
        raise ProtocolError(VALIDATION_FAILED, f"{field_name} must be a UUID")
    try:
        return str(UUID(value))
    except ValueError as exc:
        raise ProtocolError(VALIDATION_FAILED, f"{field_name} is invalid") from exc


def _device_ids(values: Sequence[str]) -> list[str]:
    if not values or len(values) > 100:
        raise ProtocolError(VALIDATION_FAILED, "task must target between 1 and 100 devices")
    parsed = [_uuid(value, "target device_id") for value in values]
    if len(parsed) != len(set(parsed)):
        raise ProtocolError(VALIDATION_FAILED, "task target devices must be unique")
    return parsed


def _package_name(value: object) -> str:
    if not isinstance(value, str) or not PACKAGE_NAME_RE.fullmatch(value) or len(value) > 255:
        raise ProtocolError(VALIDATION_FAILED, "package_name is invalid")
    return value


def _sha256(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ProtocolError(VALIDATION_FAILED, f"{field_name} is invalid")
    return value


def _size_bytes(value: object, field_name: str) -> int:
    # bool is an int subclass, but it is never a valid artifact size.
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 2**63 - 1:
        raise ProtocolError(VALIDATION_FAILED, f"{field_name} is invalid")
    return value


def _install_parameters_from_artifact(artifact: Any) -> dict[str, Any]:
    """Return the single install parameter shape used on disk and on WSS."""
    metadata = artifact.metadata
    package_name = _package_name(metadata.package_name)
    version_name = metadata.version_name
    if not isinstance(version_name, str) or not version_name.strip() or len(version_name) > 255:
        raise ProtocolError(VALIDATION_FAILED, "APK version_name is invalid")
    version_code = metadata.version_code
    if isinstance(version_code, bool) or not isinstance(version_code, int) or not 0 <= version_code <= 2**63 - 1:
        raise ProtocolError(VALIDATION_FAILED, "APK version_code is invalid")
    return {
        "artifact_id": _uuid(artifact.artifact_id, "artifact_id"),
        "sha256": _sha256(artifact.sha256, "APK sha256"),
        "size_bytes": _size_bytes(artifact.size_bytes, "APK size_bytes"),
        "package_name": package_name,
        "version_name": version_name.strip(),
        "version_code": version_code,
        "certificate_sha256": _sha256(metadata.certificate_sha256, "APK certificate_sha256"),
    }


_EXECUTION_SELECT = """SELECT e.execution_id, e.task_id, e.device_id, t.request_id, t.kind, t.parameters_json,
    e.status, e.idempotency_key, t.timeout_seconds, e.attempt_count, e.dispatched_at, e.accepted_at,
    e.started_at, e.finished_at, e.error_code, e.error_message, e.result_json
    FROM task_executions e JOIN tasks t ON t.task_id=e.task_id"""

_SUMMARY_SQL = """SELECT t.task_id, t.kind, t.status, t.request_id, t.parameters_json, t.timeout_seconds, t.created_at,
    COUNT(e.execution_id) AS total_count,
    SUM(CASE WHEN e.status='queued' THEN 1 ELSE 0 END) AS queued_count,
    SUM(CASE WHEN e.status IN ('dispatched','accepted','running','awaiting_user_confirmation') THEN 1 ELSE 0 END) AS active_count,
    SUM(CASE WHEN e.status='succeeded' THEN 1 ELSE 0 END) AS succeeded_count,
    SUM(CASE WHEN e.status IN ('failed','timed_out') THEN 1 ELSE 0 END) AS failed_count,
    SUM(CASE WHEN e.status='cancelled' THEN 1 ELSE 0 END) AS cancelled_count
    FROM tasks t JOIN task_executions e ON e.task_id=t.task_id"""
