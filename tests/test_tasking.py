import base64
import json
import hashlib
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from ahrc.control import ControlCore, Session
from ahrc.artifacts import ApkMetadata, ArtifactRecord
from ahrc.database import Database
from ahrc.errors import VALIDATION_FAILED, ProtocolError
from ahrc.gateway import WebSocketGateway
from ahrc.pairing import PairingService
from ahrc.provisioning import ProvisioningBroker
from ahrc.protocol import Envelope, MAX_MESSAGE_BYTES
from ahrc.tasking import TaskExecution, TaskService


def envelope(message_type, device_id, request_id, payload):
    return Envelope.from_json(
        json.dumps(
            {
                "protocol_version": 1,
                "message_id": str(uuid4()),
                "type": message_type,
                "sent_at": "2026-08-25T12:00:00Z",
                "device_id": device_id,
                "request_id": request_id,
                "payload": payload,
            }
        )
    )


class _FakeWebSocket:
    def __init__(self):
        self.sent = []

    async def send(self, value):
        self.sent.append(value)


class _MemoryArtifactProvider:
    def __init__(self, record: ArtifactRecord, content: bytes):
        self.record = record
        self.content = content

    async def get(self, artifact_id: str):
        return self.record if artifact_id == self.record.artifact_id else None

    async def iter_chunks(self, artifact_id: str, chunk_size: int = 256 * 1024):
        if artifact_id != self.record.artifact_id:
            return
        for offset in range(0, len(self.content), chunk_size):
            yield self.content[offset : offset + chunk_size]


class TaskingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.tempdir.name) / "ahrc.sqlite3")
        await self.database.initialize()
        self.sent: list[TaskExecution] = []

        async def sender(execution):
            self.sent.append(execution)
            return True

        self.tasks = TaskService(self.database, sender, global_concurrency=3)
        self.core = ControlCore(self.database, task_service=self.tasks)
        self.pairing = PairingService(self.database)

    async def asyncTearDown(self):
        await self.database.close()
        self.tempdir.cleanup()

    async def _device(self, label, online=True):
        offer = await self.pairing.create_offer("wss://192.0.2.4:8443", "a" * 64)
        await self.pairing.submit_request(offer.pairing_id, offer.secret, f"tasking-device-{label}", {"brand": "Xiaomi"}, [])
        provisioned = await self.pairing.approve(offer.pairing_id)
        if not online:
            return provisioned, None
        session, _ = await self.core.accept_hello(
            envelope(
                "agent.hello",
                provisioned.device_id,
                str(uuid4()),
                {"device_credential": provisioned.device_credential, "agent_version": "0.1.0"},
            ),
            "192.0.2.33",
        )
        return provisioned, session

    async def test_online_devices_dispatch_concurrently_up_to_global_limit(self):
        first, _ = await self._device("one")
        second, _ = await self._device("two")

        summary = await self.tasks.create_app_uninstall([first.device_id, second.device_id], "com.example.remove")

        self.assertEqual(summary.total_count, 2)
        self.assertEqual({item.device_id for item in self.sent}, {first.device_id, second.device_id})
        details = await self.tasks.execution_details(summary.task_id)
        self.assertEqual({item.status for item in details}, {"dispatched"})

    async def test_same_device_is_serialized_until_first_execution_is_terminal(self):
        device, _ = await self._device("serial")
        first = await self.tasks.create_app_uninstall([device.device_id], "com.example.first")
        second = await self.tasks.create_app_uninstall([device.device_id], "com.example.second")
        self.assertEqual(len(self.sent), 1)
        first_execution = self.sent[0]
        await self.tasks.record_completed(
            device.device_id,
            first_execution.request_id,
            {
                "task_id": first.task_id,
                "execution_id": first_execution.execution_id,
                "status": "succeeded",
                "completed_at": "2026-08-25T12:02:00Z",
                "result": {"package_name": "com.example.first", "verified_not_installed": True},
            },
        )

        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[1].task_id, second.task_id)
        self.assertEqual((await self.tasks.execution_details(first.task_id))[0].status, "succeeded")
        self.assertEqual((await self.tasks.execution_details(second.task_id))[0].status, "dispatched")

    async def test_offline_target_remains_queued_then_dispatches_after_online(self):
        device, _ = await self._device("offline", online=False)
        summary = await self.tasks.create_app_uninstall([device.device_id], "com.example.offline")
        self.assertEqual(self.sent, [])
        self.assertEqual((await self.tasks.execution_details(summary.task_id))[0].status, "queued")

        await self.core.accept_hello(
            envelope(
                "agent.hello",
                device.device_id,
                str(uuid4()),
                {"device_credential": device.device_credential, "agent_version": "0.1.0"},
            ),
            "192.0.2.33",
        )
        await self.tasks.dispatch_available()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0].task_id, summary.task_id)

    async def test_unavailable_session_does_not_block_other_online_device(self):
        first, _ = await self._device("unavailable-one")
        second, _ = await self._device("unavailable-two")
        calls = []

        async def selective_sender(execution):
            calls.append(execution)
            return execution.device_id == second.device_id

        self.tasks.set_sender(selective_sender)
        summary = await self.tasks.create_app_uninstall([first.device_id, second.device_id], "com.example.remove")

        self.assertEqual({item.device_id for item in calls}, {first.device_id, second.device_id})
        self.assertEqual(len(calls), 2)
        states = {item.device_id: item.status for item in await self.tasks.execution_details(summary.task_id)}
        self.assertEqual(states, {first.device_id: "queued", second.device_id: "dispatched"})

    async def test_gateway_restart_requeues_only_unacknowledged_dispatch(self):
        device, _ = await self._device("restart")
        summary = await self.tasks.create_app_uninstall([device.device_id], "com.example.restart")
        self.assertEqual((await self.tasks.execution_details(summary.task_id))[0].status, "dispatched")

        await self.tasks.reconcile_after_gateway_restart()

        execution = (await self.tasks.execution_details(summary.task_id))[0]
        self.assertEqual(execution.status, "queued")
        self.assertIsNone(execution.dispatched_at)

    async def test_lifecycle_is_idempotent_and_rejects_conflicting_terminal_result(self):
        device, session = await self._device("lifecycle")
        summary = await self.tasks.create_app_uninstall([device.device_id], "com.example.lifecycle")
        execution = self.sent[0]
        accepted = {
            "task_id": summary.task_id,
            "execution_id": execution.execution_id,
            "idempotency_key": execution.idempotency_key,
            "accepted_at": "2026-08-25T12:01:00Z",
        }
        await self.core.receive(session, envelope("task.accepted", device.device_id, execution.request_id, accepted))
        await self.core.receive(
            session,
            envelope(
                "task.progress",
                device.device_id,
                execution.request_id,
                {
                    "task_id": summary.task_id,
                    "execution_id": execution.execution_id,
                    "state": "running",
                    "occurred_at": "2026-08-25T12:01:05Z",
                    "message": "Android package operation requested",
                },
            ),
        )
        await self.core.receive(
            session,
            envelope(
                "task.progress",
                device.device_id,
                execution.request_id,
                {
                    "task_id": summary.task_id,
                    "execution_id": execution.execution_id,
                    "state": "awaiting_user_confirmation",
                    "occurred_at": "2026-08-25T12:01:06Z",
                },
            ),
        )
        completed = {
            "task_id": summary.task_id,
            "execution_id": execution.execution_id,
            "status": "succeeded",
            "completed_at": "2026-08-25T12:02:00Z",
            "result": {"package_name": "com.example.lifecycle", "verified_not_installed": True},
        }
        reply = await self.core.receive(session, envelope("task.completed", device.device_id, execution.request_id, completed))
        self.assertEqual(reply.payload["status"], "succeeded")
        await self.core.receive(session, envelope("task.completed", device.device_id, execution.request_id, completed))
        with self.assertRaisesRegex(ProtocolError, VALIDATION_FAILED):
            await self.core.receive(
                session,
                envelope(
                    "task.completed",
                    device.device_id,
                    execution.request_id,
                    {
                        **completed,
                        "status": "failed",
                        "error_code": "PACKAGE_UNINSTALL_FAILED",
                        "error_message": "conflicting report",
                    },
                ),
            )

    async def test_gateway_dispatches_expected_task_envelope(self):
        device, _ = await self._device("gateway")
        self.tasks.set_sender(lambda _: _false())
        summary = await self.tasks.create_app_uninstall([device.device_id], "com.example.gateway")
        execution = (await self.tasks.execution_details(summary.task_id))[0]
        socket = _FakeWebSocket()
        gateway = WebSocketGateway(self.core, self.pairing, ProvisioningBroker(), self.tasks)
        gateway._active_sessions[device.device_id] = (Session(str(uuid4()), device.device_id, "192.0.2.33"), socket)

        self.assertTrue(await gateway.dispatch_task(execution))
        message = json.loads(socket.sent[0])
        self.assertEqual(message["type"], "task.dispatch")
        self.assertEqual(message["device_id"], device.device_id)
        self.assertEqual(message["request_id"], execution.request_id)
        self.assertEqual(message["payload"], execution.dispatch_payload())

    async def test_install_uses_immutable_artifact_parameters_and_bounded_ordered_chunks(self):
        device, session = await self._device("install")
        content = (b"apk-payload-" * 17_000) + b"end"
        artifact = ArtifactRecord(
            artifact_id=str(uuid4()),
            artifact_type="apk",
            sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
            relative_path="sha256/test.apk",
            metadata=ApkMetadata("com.example.install", "2.3.4", 234, "d" * 64, "Example Install"),
            status="ready",
            created_at="2026-08-25T12:00:00Z",
        )
        provider = _MemoryArtifactProvider(artifact, content)
        self.tasks.set_artifact_provider(provider)
        gateway = WebSocketGateway(self.core, self.pairing, ProvisioningBroker(), self.tasks, provider)
        socket = _FakeWebSocket()
        gateway._active_sessions[device.device_id] = (session, socket)
        self.tasks.set_artifact_sender(gateway.deliver_artifact)

        summary = await self.tasks.create_app_install([device.device_id], artifact.artifact_id)
        execution = self.sent[-1]
        self.assertEqual(execution.kind, "app.install")
        self.assertEqual(execution.parameters, {
            "artifact_id": artifact.artifact_id,
            "sha256": artifact.sha256,
            "size_bytes": len(content),
            "package_name": "com.example.install",
            "version_name": "2.3.4",
            "version_code": 234,
            "certificate_sha256": "d" * 64,
        })

        await self.core.receive(
            session,
            envelope(
                "task.accepted",
                device.device_id,
                execution.request_id,
                {
                    "task_id": summary.task_id,
                    "execution_id": execution.execution_id,
                    "idempotency_key": execution.idempotency_key,
                    "accepted_at": "2026-08-25T12:01:00Z",
                },
            ),
        )
        messages = [json.loads(value) for value in socket.sent]
        self.assertEqual(messages[0]["type"], "artifact.transfer.start")
        self.assertEqual(messages[-1]["type"], "artifact.transfer.complete")
        self.assertTrue(all(len(value.encode("utf-8")) <= MAX_MESSAGE_BYTES for value in socket.sent))
        chunks = [message for message in messages if message["type"] == "artifact.transfer.chunk"]
        self.assertEqual([item["payload"]["sequence"] for item in chunks], list(range(len(chunks))))
        transferred = b"".join(base64.b64decode(item["payload"]["data_base64"]) for item in chunks)
        self.assertEqual(transferred, content)

        acknowledged = await self.core.receive(
            session,
            envelope(
                "artifact.transfer.ack",
                device.device_id,
                execution.request_id,
                {
                    "task_id": summary.task_id,
                    "execution_id": execution.execution_id,
                    "artifact_id": artifact.artifact_id,
                    "sha256": artifact.sha256,
                    "size_bytes": len(content),
                    "received_at": "2026-08-25T12:01:05Z",
                },
            ),
        )
        self.assertEqual(acknowledged.payload["execution_id"], execution.execution_id)
        event = await self.database.fetchone(
            "SELECT event_type FROM task_events WHERE execution_id=? ORDER BY sequence DESC LIMIT 1", (execution.execution_id,)
        )
        self.assertEqual(event["event_type"], "artifact_transfer_verified")

    async def test_install_transfer_failure_persists_verified_archive_metadata_diagnostics(self):
        device, session = await self._device("archive-diagnostics")
        content = b"signed-apk-placeholder"
        artifact = ArtifactRecord(
            artifact_id=str(uuid4()),
            artifact_type="apk",
            sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
            relative_path="sha256/test.apk",
            metadata=ApkMetadata("com.example.install", "2.3.4", 234, "d" * 64, "Example Install"),
            status="ready",
            created_at="2026-08-25T12:00:00Z",
        )
        self.tasks.set_artifact_provider(_MemoryArtifactProvider(artifact, content))
        summary = await self.tasks.create_app_install([device.device_id], artifact.artifact_id)
        execution = self.sent[-1]
        await self.core.receive(
            session,
            envelope(
                "task.accepted",
                device.device_id,
                execution.request_id,
                {
                    "task_id": summary.task_id,
                    "execution_id": execution.execution_id,
                    "idempotency_key": execution.idempotency_key,
                    "accepted_at": "2026-08-25T12:01:00Z",
                },
            ),
        )
        await self.core.receive(
            session,
            envelope(
                "artifact.transfer.failed",
                device.device_id,
                execution.request_id,
                {
                    "task_id": summary.task_id,
                    "execution_id": execution.execution_id,
                    "artifact_id": artifact.artifact_id,
                    "error_code": "ARTIFACT_TRANSFER_METADATA_MISMATCH",
                    "error_message": "APK metadata does not match the accepted task: certificate_sha256",
                    "metadata_verification": {
                        "expected": {
                            "package_name": "com.example.install",
                            "version_name": "2.3.4",
                            "version_code": 234,
                            "certificate_sha256": "d" * 64,
                        },
                        "actual": {
                            "package_name": "com.example.install",
                            "version_name": "2.3.4",
                            "version_code": 234,
                            "certificate_sha256": ["e" * 64],
                        },
                        "mismatches": ["certificate_sha256"],
                    },
                    "failed_at": "2026-08-25T12:01:05Z",
                },
            ),
        )
        event = await self.database.fetchone(
            "SELECT content_json FROM task_events WHERE execution_id=? ORDER BY sequence DESC LIMIT 1", (execution.execution_id,)
        )
        details = json.loads(event["content_json"])["metadata_verification"]
        self.assertEqual(details["actual"]["certificate_sha256"], ["e" * 64])
        self.assertEqual(details["mismatches"], ["certificate_sha256"])


async def _false():
    return False
