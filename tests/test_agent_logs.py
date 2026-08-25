import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from ahrc.agent_logs import AgentLogService, parse_log_batch
from ahrc.control import ControlCore
from ahrc.database import Database
from ahrc.errors import VALIDATION_FAILED, ProtocolError
from ahrc.pairing import PairingService
from ahrc.protocol import Envelope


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


def entry(**overrides):
    return {
        "event_id": str(uuid4()),
        "occurred_at": "2026-08-25T12:00:00Z",
        "level": "INFO",
        "component": "connection",
        "request_id": str(uuid4()),
        "task_id": None,
        "event_code": "SESSION_OPENED",
        "message": "Agent connected to the control plane",
        "details": {"attempt": 1},
        **overrides,
    }


class AgentLogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.tempdir.name) / "ahrc.sqlite3")
        await self.database.initialize()
        pairing = PairingService(self.database)
        offer = await pairing.create_offer("wss://192.0.2.4:8443", "a" * 64)
        await pairing.submit_request(offer.pairing_id, offer.secret, "logging-device-key", {"brand": "Xiaomi"}, [])
        self.provisioned = await pairing.approve(offer.pairing_id)
        self.logs = AgentLogService(self.database)
        self.core = ControlCore(self.database, agent_log_service=self.logs)
        self.session, _ = await self.core.accept_hello(
            envelope(
                "agent.hello",
                self.provisioned.device_id,
                str(uuid4()),
                {"device_credential": self.provisioned.device_credential, "agent_version": "0.1.0"},
            ),
            "192.0.2.33",
        )

    async def asyncTearDown(self):
        await self.database.close()
        self.tempdir.cleanup()

    async def test_batch_is_persisted_and_duplicate_events_are_idempotent(self):
        first = entry()
        second = entry(level="WARNING", event_code="INVENTORY_FAILED", message="Inventory collection failed")
        request_id = str(uuid4())
        reply = await self.core.receive(
            self.session,
            envelope("log.batch", self.provisioned.device_id, request_id, {"entries": [first, second]}),
        )
        self.assertEqual(reply.payload, {"accepted": 2, "duplicates": 0})
        duplicate_reply = await self.core.receive(
            self.session,
            envelope("log.batch", self.provisioned.device_id, str(uuid4()), {"entries": [first, second]}),
        )
        self.assertEqual(duplicate_reply.payload, {"accepted": 0, "duplicates": 2})
        entries = await self.logs.list_events(self.provisioned.device_id)
        self.assertEqual([item.event_id for item in entries], [second["event_id"], first["event_id"]])
        self.assertEqual(entries[0].details, {"attempt": 1})
        audit = await self.database.fetchone("SELECT result, details_json FROM audit_events WHERE action='log.batch' ORDER BY rowid DESC LIMIT 1")
        self.assertEqual(audit["result"], "accepted")
        self.assertEqual(json.loads(audit["details_json"]), {"accepted": 0, "duplicates": 2})

    def test_protocol_rejects_sensitive_or_malformed_entries(self):
        sensitive = entry(details={"token": "must-not-be-uploaded"})
        with self.assertRaisesRegex(ProtocolError, VALIDATION_FAILED):
            parse_log_batch({"entries": [sensitive]})
        malformed = entry(component="Connection", request_id="not-a-uuid")
        with self.assertRaisesRegex(ProtocolError, VALIDATION_FAILED):
            parse_log_batch({"entries": [malformed]})
        repeated = entry()
        with self.assertRaisesRegex(ProtocolError, VALIDATION_FAILED):
            parse_log_batch({"entries": [repeated, repeated]})
