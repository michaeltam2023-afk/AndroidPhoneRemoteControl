import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from ahrc.control import ControlCore
from ahrc.database import Database
from ahrc.errors import VALIDATION_FAILED, ProtocolError
from ahrc.gateway import WebSocketGateway
from ahrc.inventory import InventoryService, parse_inventory_collect, parse_inventory_report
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
                "sent_at": "2026-08-24T12:00:00Z",
                "device_id": device_id,
                "request_id": request_id,
                "payload": payload,
            }
        )
    )


def report(applications, applications_included=True):
    return {
        "collected_at": "2026-08-24T12:00:00Z",
        "hardware": {
            "brand": "Xiaomi",
            "manufacturer": "Xiaomi",
            "model": "Mi 8 Lite",
            "device_code": "platina",
            "cpu_abis": ["arm64-v8a"],
            "cpu_core_count": 8,
            "total_memory_bytes": 4_000_000_000,
            "storage_total_bytes": 64_000_000_000,
            "storage_available_bytes": 32_000_000_000,
            "battery_level_percent": 75,
            "is_charging": False,
        },
        "system": {
            "android_version": "9",
            "api_level": 28,
            "security_patch": "2020-01-01",
            "build_display": "MIUI 11",
            "build_incremental": "V11.0.4.0",
            "timezone": "America/Halifax",
            "language": "zh-CN",
        },
        "network": {
            "connection_type": "wifi",
            "local_ip": "192.0.2.33",
            "wifi_ssid": None,
            "wifi_ssid_unavailable_reason": "location_permission_not_granted",
            "signal_level": None,
            "signal_level_unavailable_reason": "not_collected_in_p2_a",
        },
        "agent": {
            "package_name": "com.ahrc.agent",
            "version_name": "0.1.0",
            "version_code": 1,
            "protocol_version": 1,
            "last_started_at": "2026-08-24T11:00:00Z",
            "capabilities": ["notifications"],
            "permission_status": {
                "accessibility": False,
                "notifications": True,
                "unknown_sources_install": False,
                "battery_optimization_ignored": False,
            },
        },
        "applications_included": applications_included,
        "applications": applications,
        **({} if applications_included else {"applications_unavailable_reason": "not_requested"}),
    }


def app(package_name, version_code, version_name):
    return {
        "package_name": package_name,
        "app_name": package_name.rsplit(".", 1)[-1],
        "version_name": version_name,
        "version_code": version_code,
        "is_system_app": False,
        "first_install_at": "2026-08-01T12:00:00Z",
        "last_update_at": "2026-08-20T12:00:00Z",
    }


class InventoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.tempdir.name) / "ahrc.sqlite3")
        await self.database.initialize()
        self.pairing = PairingService(self.database)
        offer = await self.pairing.create_offer("wss://192.0.2.4:8443", "a" * 64)
        await self.pairing.submit_request(offer.pairing_id, offer.secret, "inventory-device-key", {"brand": "Xiaomi", "model": "Mi 8 Lite"}, [])
        self.provisioned = await self.pairing.approve(offer.pairing_id)
        self.inventory = InventoryService(self.database)
        self.core = ControlCore(self.database, inventory_service=self.inventory)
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

    async def test_inventory_report_persists_snapshot_and_reconciles_apps(self):
        first = report([app("com.example.keep", 1, "1.0"), app("com.example.removed", 1, "1.0")])
        reply = await self.core.receive(
            self.session,
            envelope("inventory.report", self.provisioned.device_id, str(uuid4()), first),
        )
        self.assertEqual(reply.type, "session.ack")
        self.assertIn("snapshot_id", reply.payload)
        snapshot = await self.inventory.latest_snapshot(self.provisioned.device_id)
        self.assertEqual(snapshot.hardware["model"], "Mi 8 Lite")
        self.assertEqual(snapshot.application_count, 2)

        second = report([app("com.example.keep", 2, "2.0"), app("com.example.added", 1, "1.0")])
        await self.core.receive(
            self.session,
            envelope("inventory.report", self.provisioned.device_id, str(uuid4()), second),
        )
        changes = await self.inventory.latest_application_changes(self.provisioned.device_id)
        self.assertEqual((changes.added, changes.removed, changes.changed, changes.comparable), (1, 1, 1, True))
        rows = await self.database.fetchall(
            "SELECT package_name, version_code, is_present FROM installed_apps WHERE device_id=? ORDER BY package_name",
            (self.provisioned.device_id,),
        )
        self.assertEqual(
            [(row["package_name"], row["version_code"], row["is_present"]) for row in rows],
            [("com.example.added", 1, 1), ("com.example.keep", 2, 1), ("com.example.removed", 1, 0)],
        )
        audit = await self.database.fetchone("SELECT details_json FROM audit_events WHERE action='inventory.report' ORDER BY occurred_at DESC LIMIT 1")
        self.assertNotIn("com.example.keep", audit["details_json"])

    async def test_collection_request_uses_sender_and_writes_audit_event(self):
        sent = []

        async def sender(device_id, include_apps):
            sent.append((device_id, include_apps))
            return "00000000-0000-0000-0000-000000000001"

        self.inventory.set_collection_sender(sender)
        request_id = await self.inventory.request_collection(self.provisioned.device_id, include_apps=False)
        self.assertEqual(request_id, "00000000-0000-0000-0000-000000000001")
        self.assertEqual(sent, [(self.provisioned.device_id, False)])
        audit = await self.database.fetchone("SELECT result, details_json FROM audit_events WHERE action='inventory.collect'")
        self.assertEqual(audit["result"], "dispatched")
        self.assertEqual(json.loads(audit["details_json"]), {"include_apps": False})

    async def test_gateway_dispatches_inventory_collect_to_active_device_session(self):
        class RecordingSocket:
            def __init__(self):
                self.messages = []

            async def send(self, message):
                self.messages.append(message)

        socket = RecordingSocket()
        gateway = WebSocketGateway(self.core, self.pairing, ProvisioningBroker())
        gateway._active_sessions[self.provisioned.device_id] = (self.session, socket)
        request_id = await gateway.request_inventory(self.provisioned.device_id, include_apps=False)
        self.assertIsNotNone(request_id)
        dispatched = Envelope.from_json(socket.messages[0])
        self.assertEqual(dispatched.type, "inventory.collect")
        self.assertEqual(dispatched.device_id, self.provisioned.device_id)
        self.assertEqual(dispatched.request_id, request_id)
        self.assertEqual(dispatched.payload, {"include_apps": False})
        self.assertIsNone(await gateway.request_inventory(str(uuid4())))

    def test_inventory_protocol_rejects_inconsistent_application_payload(self):
        with self.assertRaisesRegex(ProtocolError, VALIDATION_FAILED):
            parse_inventory_report(report([app("com.example.app", 1, "1.0")], applications_included=False))
        self.assertFalse(parse_inventory_collect({"include_apps": False}))
        with self.assertRaisesRegex(ProtocolError, VALIDATION_FAILED):
            parse_inventory_collect({"include_apps": "yes"})

    def test_inventory_protocol_rejects_missing_required_field_reason_and_oversized_payload(self):
        invalid = report([])
        invalid["network"]["wifi_ssid"] = None
        invalid["network"].pop("wifi_ssid_unavailable_reason")
        with self.assertRaisesRegex(ProtocolError, VALIDATION_FAILED):
            parse_inventory_report(invalid)

        oversized = report(
            [
                {
                    **app(f"com.example.app{index}", 1, "1.0"),
                    "app_name": "a" * 4_096,
                }
                for index in range(65)
            ]
        )
        with self.assertRaisesRegex(ProtocolError, VALIDATION_FAILED):
            parse_inventory_report(oversized)
