import asyncio
import json
import logging
import socket
import ssl
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from websockets.exceptions import ConnectionClosedError

from ahrc.certificates import CertificateStore
from ahrc.database import Database
from ahrc.errors import DEVICE_OFFLINE, ProtocolError
from ahrc.gateway import WebSocketGateway, _AbortedHandshakeFilter, _build_tls_context
from ahrc.pairing import PairingService
from ahrc.provisioning import ProvisioningBroker
from ahrc.protocol import Envelope


class CertificateTests(unittest.IsolatedAsyncioTestCase):
    async def test_first_start_creates_reusable_certificate_bundle(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = CertificateStore(Path(temporary) / "certificates", "192.0.2.10")
            first = await store.ensure()
            second = await store.ensure()
            self.assertTrue(first.ca_certificate_path.is_file())
            self.assertTrue(first.server_private_key_path.is_file())
            self.assertEqual(len(first.server_fingerprint), 64)
            self.assertEqual(first.server_fingerprint, second.server_fingerprint)

    def test_aborted_handshake_is_not_reported_as_a_gateway_error(self):
        error = EOFError("connection closed while reading HTTP request line")
        record = logging.LogRecord("test", logging.ERROR, __file__, 1, "opening handshake failed", (), (type(error), error, None))
        self.assertFalse(_AbortedHandshakeFilter().filter(record))

    def test_malformed_handshake_is_still_reported(self):
        error = ValueError("bad request")
        record = logging.LogRecord("test", logging.ERROR, __file__, 1, "opening handshake failed", (), (type(error), error, None))
        self.assertTrue(_AbortedHandshakeFilter().filter(record))


class ProvisioningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temporary.name) / "ahrc.sqlite3")
        await self.database.initialize()
        self.broker = ProvisioningBroker()
        self.pairing = PairingService(self.database, self.broker)

    async def asyncTearDown(self):
        await self.database.close()
        self.temporary.cleanup()

    async def _pending(self):
        offer = await self.pairing.create_offer("wss://192.0.2.10:8443", "a" * 64)
        await self.pairing.submit_request(offer.pairing_id, offer.secret, "agent-public-key", {"brand": "Xiaomi"}, ["accessibility"])
        return offer

    async def test_credential_is_delivered_once_over_live_pairing_channel(self):
        offer = await self._pending()
        delivered: list[str] = []

        async def sender(value: str) -> None:
            delivered.append(value)

        connection = object()
        request_id = str(uuid4())
        await self.broker.bind(offer.pairing_id, connection, sender, request_id)
        provisioned = await self.pairing.approve(offer.pairing_id)
        self.assertEqual(len(delivered), 1)
        message = Envelope.from_json(delivered[0])
        self.assertEqual(message.type, "pairing.approved")
        self.assertEqual(message.request_id, request_id)
        self.assertEqual(message.payload["device_id"], provisioned.device_id)
        self.assertEqual(message.payload["device_credential"], provisioned.device_credential)
        self.assertFalse(await self.broker.deliver(offer.pairing_id, provisioned))

    async def test_approval_without_live_pairing_channel_is_rolled_back(self):
        offer = await self._pending()
        with self.assertRaisesRegex(ProtocolError, DEVICE_OFFLINE):
            await self.pairing.approve(offer.pairing_id)
        device_count = await self.database.fetchone("SELECT COUNT(*) AS count FROM devices")
        pairing = await self.database.fetchone("SELECT status FROM pairing_sessions WHERE pairing_id=?", (offer.pairing_id,))
        self.assertEqual(device_count["count"], 0)
        self.assertEqual(pairing["status"], "pending_approval")

    async def test_tls_gateway_delivers_credential_to_the_live_pairing_socket(self):
        from ahrc.control import ControlCore
        from websockets.asyncio.client import connect

        offer = await self.pairing.create_offer("wss://127.0.0.1:0", "a" * 64)
        with tempfile.TemporaryDirectory() as temporary:
            certificate = await CertificateStore(Path(temporary) / "certificates", "127.0.0.1").ensure()
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
            stop_event = asyncio.Event()
            gateway_task = asyncio.create_task(
                WebSocketGateway(ControlCore(self.database), self.pairing, self.broker).serve(
                    "127.0.0.1", port, _build_tls_context(certificate.server_certificate_path, certificate.server_private_key_path), stop_event
                )
            )
            tls_client = ssl.create_default_context(cafile=certificate.ca_certificate_path)
            try:
                await asyncio.sleep(0.1)
                async with connect(f"wss://127.0.0.1:{port}", ssl=tls_client) as websocket:
                    request_id = str(uuid4())
                    await websocket.send(json.dumps({
                        "protocol_version": 1,
                        "message_id": str(uuid4()),
                        "type": "pairing.request",
                        "sent_at": "2026-08-23T12:00:00Z",
                        "request_id": request_id,
                        "payload": {
                            "pairing_id": offer.pairing_id,
                            "pairing_secret": offer.secret,
                            "public_key": "agent-public-key",
                            "hardware_summary": {"brand": "Xiaomi"},
                            "capabilities": ["accessibility"],
                        },
                    }))
                    pending = Envelope.from_json(await websocket.recv())
                    self.assertEqual(pending.type, "pairing.pending")
                    provisioned = await self.pairing.approve(offer.pairing_id)
                    delivered = Envelope.from_json(await websocket.recv())
                    self.assertEqual(delivered.type, "pairing.approved")
                    self.assertEqual(delivered.payload["device_credential"], provisioned.device_credential)
            finally:
                stop_event.set()
                await gateway_task

    async def test_gateway_treats_abrupt_websocket_close_as_normal_disconnect(self):
        from ahrc.control import ControlCore

        class AbruptlyClosedSocket:
            remote_address = None

            def __aiter__(self):
                return self

            async def __anext__(self):
                raise ConnectionClosedError(None, None)

        gateway = WebSocketGateway(ControlCore(self.database), self.pairing, self.broker)
        with self.assertNoLogs("ahrc.gateway", "ERROR"):
            await gateway.handle_connection(AbruptlyClosedSocket())
