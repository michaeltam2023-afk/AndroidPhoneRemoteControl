import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from ahrc.control import ControlCore
from ahrc.database import Database
from ahrc.device_events import DeviceStateEvents
from ahrc.errors import AUTH_FAILED, ProtocolError
from ahrc.pairing import PairingService
from ahrc.provisioning import ProvisioningBroker
from ahrc.protocol import Envelope
from ahrc.services import DeviceQueryService


def message(message_type, device_id, request_id, payload=None):
    return Envelope.from_json(json.dumps({
        "protocol_version": 1,
        "message_id": str(uuid4()),
        "type": message_type,
        "sent_at": "2026-08-23T12:00:00Z",
        "device_id": device_id,
        "request_id": request_id,
        "payload": payload or {},
    }))


class PairingAndSessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.tempdir.name) / "ahrc.sqlite3")
        await self.database.initialize()
        self.pairing = PairingService(self.database)

    async def asyncTearDown(self):
        await self.database.close()
        self.tempdir.cleanup()

    async def _provision(self):
        offer = await self.pairing.create_offer("wss://192.0.2.4:8443", "a" * 64)
        await self.pairing.submit_request(offer.pairing_id, offer.secret, "device-public-key", {"brand": "Xiaomi", "model": "Mi 8 Lite"}, ["accessibility"])
        return await self.pairing.approve(offer.pairing_id, "device-01")

    async def test_pairing_creates_device_with_only_credential_hash(self):
        provisioned = await self._provision()
        row = await self.database.fetchone("SELECT * FROM devices WHERE device_id=?", (provisioned.device_id,))
        self.assertEqual(row["status"], "offline")
        self.assertNotEqual(row["credential_hash"], provisioned.device_credential)

    async def test_invalid_pairing_secret_is_rejected(self):
        offer = await self.pairing.create_offer("wss://192.0.2.4:8443", "a" * 64)
        with self.assertRaisesRegex(ProtocolError, AUTH_FAILED):
            await self.pairing.submit_request(offer.pairing_id, "wrong", "key", {}, [])

    async def test_pending_pairing_can_reconnect_only_from_the_same_public_key(self):
        offer = await self.pairing.create_offer("wss://192.0.2.4:8443", "a" * 64)
        await self.pairing.submit_request(offer.pairing_id, offer.secret, "device-public-key", {"brand": "Xiaomi"}, ["notifications"])
        await self.pairing.submit_request(offer.pairing_id, offer.secret, "device-public-key", {"brand": "Xiaomi"}, ["accessibility"])
        pending = await self.pairing.list_pending()
        self.assertEqual(pending[0].capabilities, ("accessibility",))
        audit = await self.database.fetchone("SELECT action FROM audit_events WHERE action='pairing.reconnect'")
        self.assertEqual(audit["action"], "pairing.reconnect")
        with self.assertRaisesRegex(ProtocolError, "another device"):
            await self.pairing.submit_request(offer.pairing_id, offer.secret, "different-device-public-key", {"brand": "Xiaomi"}, [])

    async def test_expired_pending_pairing_is_not_listed_or_approved(self):
        offer = await self.pairing.create_offer("wss://192.0.2.4:8443", "a" * 64)
        await self.pairing.submit_request(offer.pairing_id, offer.secret, "device-public-key", {"brand": "Xiaomi"}, [])
        await self.database.execute("UPDATE pairing_sessions SET expires_at=? WHERE pairing_id=?", ("2020-01-01T00:00:00Z", offer.pairing_id))
        self.assertEqual(await self.pairing.list_pending(), [])
        session = await self.database.fetchone("SELECT status FROM pairing_sessions WHERE pairing_id=?", (offer.pairing_id,))
        self.assertEqual(session["status"], "expired")
        with self.assertRaisesRegex(ProtocolError, "not awaiting approval"):
            await self.pairing.approve(offer.pairing_id)

    async def test_pending_pairing_and_device_query_read_models(self):
        offer = await self.pairing.create_offer("wss://192.0.2.4:8443", "a" * 64)
        await self.pairing.submit_request(offer.pairing_id, offer.secret, "device-public-key", {"brand": "Xiaomi", "model": "Mi 8 Lite"}, ["notifications", "accessibility"])
        pending = await self.pairing.list_pending()
        self.assertEqual(pending[0].model, "Mi 8 Lite")
        self.assertEqual(pending[0].capabilities, ("accessibility", "notifications"))
        provisioned = await self.pairing.approve(offer.pairing_id, "lab-01")
        devices = await DeviceQueryService(self.database).list_devices("lab")
        self.assertEqual(devices[0].device_id, provisioned.device_id)
        audit = await self.database.fetchone("SELECT action FROM audit_events WHERE action='pairing.approve'")
        self.assertEqual(audit["action"], "pairing.approve")

    async def test_authenticated_hello_and_heartbeat_update_device(self):
        provisioned = await self._provision()
        core = ControlCore(self.database)
        request_id = str(uuid4())
        hello = message("agent.hello", provisioned.device_id, request_id, {"device_credential": provisioned.device_credential, "agent_version": "0.1.0"})
        session, ack = await core.accept_hello(hello, "192.0.2.33")
        self.assertEqual(ack.type, "session.ack")
        reply = await core.receive(session, message("session.heartbeat", provisioned.device_id, request_id))
        self.assertEqual(reply.type, "session.ack")
        row = await self.database.fetchone("SELECT status, last_online_at FROM devices WHERE device_id=?", (provisioned.device_id,))
        self.assertEqual(row["status"], "online")
        self.assertIsNotNone(row["last_online_at"])

    async def test_device_state_changes_are_published_after_each_persisted_transition(self):
        events = DeviceStateEvents()
        observed = []
        events.subscribe(observed.append)
        pairing = PairingService(self.database, device_events=events)
        offer = await pairing.create_offer("wss://192.0.2.4:8443", "a" * 64)
        await pairing.submit_request(offer.pairing_id, offer.secret, "event-device-key", {"brand": "Xiaomi"}, [])
        provisioned = await pairing.approve(offer.pairing_id)
        core = ControlCore(self.database, events)
        session, _ = await core.accept_hello(
            message("agent.hello", provisioned.device_id, str(uuid4()), {"device_credential": provisioned.device_credential}), None
        )
        await core.receive(session, message("session.heartbeat", provisioned.device_id, str(uuid4())))
        await core.disconnect(session, "closed")
        await pairing.revoke_device(provisioned.device_id)

        self.assertEqual(
            [(event.previous_status, event.status, event.reason) for event in observed],
            [
                (None, "offline", "pairing_approved"),
                ("offline", "online", "session_connected"),
                ("online", "online", "heartbeat"),
                ("online", "offline", "closed"),
                ("offline", "recovery_required", "authorization_revoked"),
            ],
        )
        self.assertTrue(all(event.device_id == provisioned.device_id for event in observed))

    async def test_closing_an_old_session_does_not_mark_a_new_session_offline(self):
        provisioned = await self._provision()
        core = ControlCore(self.database)
        payload = {"device_credential": provisioned.device_credential, "agent_version": "0.1.0"}
        old_session, _ = await core.accept_hello(message("agent.hello", provisioned.device_id, str(uuid4()), payload), "192.0.2.33")
        new_session, _ = await core.accept_hello(message("agent.hello", provisioned.device_id, str(uuid4()), payload), "192.0.2.33")
        await core.disconnect(old_session, "replaced")
        row = await self.database.fetchone("SELECT status FROM devices WHERE device_id=?", (provisioned.device_id,))
        self.assertEqual(row["status"], "online")
        await core.disconnect(new_session, "closed")
        row = await self.database.fetchone("SELECT status FROM devices WHERE device_id=?", (provisioned.device_id,))
        self.assertEqual(row["status"], "offline")

    async def test_gateway_restart_marks_unclosed_sessions_offline(self):
        provisioned = await self._provision()
        first_core = ControlCore(self.database)
        payload = {"device_credential": provisioned.device_credential, "agent_version": "0.1.0"}
        session, _ = await first_core.accept_hello(message("agent.hello", provisioned.device_id, str(uuid4()), payload), "192.0.2.33")

        restarted_core = ControlCore(self.database)
        await restarted_core.reconcile_after_gateway_restart()

        device = await self.database.fetchone("SELECT status FROM devices WHERE device_id=?", (provisioned.device_id,))
        session_row = await self.database.fetchone("SELECT disconnected_at, disconnect_reason FROM device_sessions WHERE session_id=?", (session.session_id,))
        self.assertEqual(device["status"], "offline")
        self.assertIsNotNone(session_row["disconnected_at"])
        self.assertEqual(session_row["disconnect_reason"], "gateway_restarted")

    async def test_hello_requires_credential(self):
        provisioned = await self._provision()
        with self.assertRaisesRegex(ProtocolError, AUTH_FAILED):
            await ControlCore(self.database).accept_hello(message("agent.hello", provisioned.device_id, str(uuid4()), {}), None)

    async def test_recovery_pairing_reuses_device_id_and_rotates_credential(self):
        broker = ProvisioningBroker()
        pairing = PairingService(self.database, broker)

        first_offer = await pairing.create_offer("wss://192.0.2.4:8443", "a" * 64)
        await pairing.submit_request(first_offer.pairing_id, first_offer.secret, "device-public-key", {"brand": "Xiaomi", "model": "Mi 8 Lite"}, ["notifications"])
        async def first_sender(_: str) -> None:
            pass

        await broker.bind(first_offer.pairing_id, object(), first_sender, str(uuid4()))
        first = await pairing.approve(first_offer.pairing_id, "lab-01")

        recovery_offer = await pairing.create_offer("wss://192.0.2.4:8443", "a" * 64)
        await pairing.submit_request(recovery_offer.pairing_id, recovery_offer.secret, "device-public-key", {"brand": "Xiaomi", "model": "Mi 8 Lite"}, ["accessibility"])
        pending = await pairing.list_pending()
        self.assertEqual(len(pending), 1)
        self.assertTrue(pending[0].is_recovery)
        self.assertEqual(pending[0].existing_device_id, first.device_id)
        recovered_delivery: list[str] = []

        async def recovered_sender(value: str) -> None:
            recovered_delivery.append(value)

        await broker.bind(recovery_offer.pairing_id, object(), recovered_sender, str(uuid4()))
        recovered = await pairing.approve(recovery_offer.pairing_id)

        self.assertEqual(recovered.device_id, first.device_id)
        self.assertNotEqual(recovered.device_credential, first.device_credential)
        count = await self.database.fetchone("SELECT COUNT(*) AS count FROM devices")
        self.assertEqual(count["count"], 1)
        row = await self.database.fetchone("SELECT credential_hash, status FROM devices WHERE device_id=?", (first.device_id,))
        self.assertEqual(row["credential_hash"], ControlCore._credential_hash(recovered.device_credential))
        self.assertEqual(row["status"], "offline")
        self.assertEqual(Envelope.from_json(recovered_delivery[0]).payload["device_id"], first.device_id)
        audit = await self.database.fetchone("SELECT action FROM audit_events WHERE action='pairing.recover'")
        self.assertEqual(audit["action"], "pairing.recover")

    async def test_failed_recovery_delivery_restores_original_credential(self):
        broker = ProvisioningBroker()
        pairing = PairingService(self.database, broker)
        first_offer = await pairing.create_offer("wss://192.0.2.4:8443", "a" * 64)
        await pairing.submit_request(first_offer.pairing_id, first_offer.secret, "device-public-key", {"brand": "Xiaomi"}, [])

        async def sender(_: str) -> None:
            pass

        await broker.bind(first_offer.pairing_id, object(), sender, str(uuid4()))
        first = await pairing.approve(first_offer.pairing_id)
        before = await self.database.fetchone("SELECT credential_hash, status FROM devices WHERE device_id=?", (first.device_id,))

        recovery_offer = await pairing.create_offer("wss://192.0.2.4:8443", "a" * 64)
        await pairing.submit_request(recovery_offer.pairing_id, recovery_offer.secret, "device-public-key", {"brand": "Xiaomi"}, [])
        with self.assertRaisesRegex(ProtocolError, "DEVICE_OFFLINE"):
            await pairing.approve(recovery_offer.pairing_id)

        after = await self.database.fetchone("SELECT credential_hash, status FROM devices WHERE device_id=?", (first.device_id,))
        self.assertEqual(after, before)
        count = await self.database.fetchone("SELECT COUNT(*) AS count FROM devices")
        self.assertEqual(count["count"], 1)

    async def test_revoked_device_requires_recovery_pairing(self):
        provisioned = await self._provision()
        await self.pairing.revoke_device(provisioned.device_id)
        row = await self.database.fetchone("SELECT status FROM devices WHERE device_id=?", (provisioned.device_id,))
        self.assertEqual(row["status"], "recovery_required")
        hello = message("agent.hello", provisioned.device_id, str(uuid4()), {"device_credential": provisioned.device_credential})
        with self.assertRaisesRegex(ProtocolError, "authorization was revoked"):
            await ControlCore(self.database).accept_hello(hello, None)

        recovery_offer = await self.pairing.create_offer("wss://192.0.2.4:8443", "a" * 64)
        await self.pairing.submit_request(recovery_offer.pairing_id, recovery_offer.secret, "device-public-key", {"brand": "Xiaomi", "model": "Mi 8 Lite"}, [])
        recovered = await self.pairing.approve(recovery_offer.pairing_id)
        self.assertEqual(recovered.device_id, provisioned.device_id)
        row = await self.database.fetchone("SELECT status FROM devices WHERE device_id=?", (provisioned.device_id,))
        self.assertEqual(row["status"], "offline")
