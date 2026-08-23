import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from ahrc.control import ControlCore
from ahrc.database import Database
from ahrc.errors import AUTH_FAILED, ProtocolError
from ahrc.pairing import PairingService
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

    async def test_hello_requires_credential(self):
        provisioned = await self._provision()
        with self.assertRaisesRegex(ProtocolError, AUTH_FAILED):
            await ControlCore(self.database).accept_hello(message("agent.hello", provisioned.device_id, str(uuid4()), {}), None)
