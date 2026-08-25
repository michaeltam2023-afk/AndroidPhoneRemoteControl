import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from ahrc.configuration import ConfigurationService, canonical_json, parse_config_apply
from ahrc.control import ControlCore
from ahrc.database import Database
from ahrc.errors import DEVICE_OFFLINE, VALIDATION_FAILED, ProtocolError
from ahrc.gateway import WebSocketGateway
from ahrc.pairing import PairingService
from ahrc.provisioning import ProvisioningBroker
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


def config_payload(version=1, **overrides):
    payload = {
        "heartbeat_seconds": 30,
        "inventory_interval_hours": 24,
        "log_level": "INFO",
        "allowed_script_ids": [],
        **overrides,
    }
    return {
        "config_id": "agent-default",
        "version": version,
        "issued_at": "2026-08-25T12:00:00Z",
        "payload_sha256": hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest(),
        "payload": payload,
    }


class ConfigurationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.tempdir.name) / "ahrc.sqlite3")
        await self.database.initialize()
        pairing = PairingService(self.database)
        offer = await pairing.create_offer("wss://192.0.2.4:8443", "a" * 64)
        await pairing.submit_request(offer.pairing_id, offer.secret, "configuration-device-key", {"brand": "Xiaomi"}, [])
        self.provisioned = await pairing.approve(offer.pairing_id)
        self.sent = []

        async def sender(device_id, configuration, request_id):
            self.sent.append((device_id, configuration, request_id))
            return True

        self.configurations = ConfigurationService(self.database, sender)
        self.core = ControlCore(self.database, configuration_service=self.configurations)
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

    async def test_dispatch_and_applied_receipt_persist_current_configuration(self):
        configuration = parse_config_apply(config_payload())
        request_id = await self.configurations.dispatch(self.provisioned.device_id, configuration)
        self.assertEqual(self.sent[0][0], self.provisioned.device_id)
        self.assertEqual(self.sent[0][1], configuration)
        self.assertEqual(self.sent[0][2], request_id)

        reply = await self.core.receive(
            self.session,
            envelope(
                "config.applied",
                self.provisioned.device_id,
                request_id,
                {
                    "config_id": configuration.config_id,
                    "version": configuration.version,
                    "payload_sha256": configuration.payload_sha256,
                    "applied_at": "2026-08-25T12:01:00Z",
                },
            ),
        )
        self.assertEqual(reply.type, "session.ack")
        state = await self.configurations.latest_device_state(self.provisioned.device_id)
        self.assertEqual((state.status, state.version, state.error_code), ("applied", 1, None))
        device = await self.database.fetchone("SELECT current_config_version FROM devices WHERE device_id=?", (self.provisioned.device_id,))
        self.assertEqual(device["current_config_version"], 1)
        self.assertEqual(await self.configurations.next_version("agent-default"), 2)

    async def test_failed_receipt_is_recorded_without_changing_current_version(self):
        configuration = parse_config_apply(config_payload())
        request_id = await self.configurations.dispatch(self.provisioned.device_id, configuration)
        await self.core.receive(
            self.session,
            envelope(
                "config.apply.failed",
                self.provisioned.device_id,
                request_id,
                {
                    "config_id": configuration.config_id,
                    "version": configuration.version,
                    "payload_sha256": configuration.payload_sha256,
                    "error_code": "VALIDATION_FAILED",
                    "error_message": "configuration payload is invalid",
                    "failed_at": "2026-08-25T12:01:00Z",
                },
            ),
        )
        state = await self.configurations.latest_device_state(self.provisioned.device_id)
        self.assertEqual((state.status, state.error_code), ("failed", "VALIDATION_FAILED"))
        device = await self.database.fetchone("SELECT current_config_version FROM devices WHERE device_id=?", (self.provisioned.device_id,))
        self.assertIsNone(device["current_config_version"])

    async def test_invalid_hash_and_offline_dispatch_are_rejected(self):
        invalid = config_payload()
        invalid["payload_sha256"] = "0" * 64
        with self.assertRaisesRegex(ProtocolError, VALIDATION_FAILED):
            parse_config_apply(invalid)

        async def offline_sender(*_):
            return False

        offline = ConfigurationService(self.database, offline_sender)
        configuration = parse_config_apply(config_payload(version=2))
        with self.assertRaisesRegex(ProtocolError, DEVICE_OFFLINE):
            await offline.dispatch(self.provisioned.device_id, configuration)
        state = await offline.latest_device_state(self.provisioned.device_id)
        self.assertEqual((state.status, state.error_code), ("failed", DEVICE_OFFLINE))

    async def test_gateway_sends_staged_configuration_with_existing_request_id(self):
        class RecordingSocket:
            def __init__(self):
                self.messages = []

            async def send(self, value):
                self.messages.append(value)

        socket = RecordingSocket()
        gateway = WebSocketGateway(self.core, PairingService(self.database), ProvisioningBroker())
        gateway._active_sessions[self.provisioned.device_id] = (self.session, socket)
        configuration = parse_config_apply(config_payload())
        request_id = str(uuid4())
        self.assertTrue(await gateway.send_configuration(self.provisioned.device_id, configuration, request_id))
        sent = Envelope.from_json(socket.messages[0])
        self.assertEqual((sent.type, sent.request_id, sent.payload), ("config.apply", request_id, configuration.as_payload()))
