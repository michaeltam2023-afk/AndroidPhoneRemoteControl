"""Inventory protocol validation, persistence and read models for P2-A."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any
from uuid import uuid4

from loguru import logger

from .database import Database
from .errors import DEVICE_OFFLINE, VALIDATION_FAILED, ProtocolError
from .protocol import MAX_MESSAGE_BYTES, parse_utc_timestamp, utc_iso

CollectionSender = Callable[[str, bool], Awaitable[str | None]]

# The envelope itself needs a few hundred bytes for IDs and routing fields.
# Keep the payload below this limit so a valid inventory payload can always be
# put inside the protocol's 256 KiB text-message ceiling.
MAX_INVENTORY_REPORT_BYTES = MAX_MESSAGE_BYTES - 1_024


@dataclass(frozen=True, slots=True)
class InstalledApplication:
    package_name: str
    app_name: str | None
    version_name: str | None
    version_code: int | None
    is_system_app: bool | None
    first_install_at: str | None
    last_update_at: str | None
    unavailable_reason: str | None = None


@dataclass(frozen=True, slots=True)
class InventoryReport:
    collected_at: str
    hardware: dict[str, Any]
    system: dict[str, Any]
    network: dict[str, Any]
    agent: dict[str, Any]
    applications_included: bool
    applications: tuple[InstalledApplication, ...]
    applications_unavailable_reason: str | None = None

    def canonical_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, separators=(",", ":"), sort_keys=True)


@dataclass(frozen=True, slots=True)
class ApplicationChanges:
    added: int
    removed: int
    changed: int
    comparable: bool


@dataclass(frozen=True, slots=True)
class InventoryIngestResult:
    snapshot_id: str
    content_hash: str
    application_changes: ApplicationChanges


@dataclass(frozen=True, slots=True)
class DeviceSnapshot:
    snapshot_id: str
    collected_at: str
    hardware: dict[str, Any]
    system: dict[str, Any]
    network: dict[str, Any]
    agent: dict[str, Any]
    applications_included: bool
    application_count: int
    applications_unavailable_reason: str | None
    content_hash: str


def parse_inventory_collect(payload: dict[str, Any]) -> bool:
    """Validate an ``inventory.collect`` command and return include_apps."""
    include_apps = payload.get("include_apps", True)
    if not isinstance(include_apps, bool):
        raise ProtocolError(VALIDATION_FAILED, "inventory.collect include_apps must be a boolean")
    return include_apps


def parse_inventory_report(payload: dict[str, Any]) -> InventoryReport:
    """Validate the bounded, forward-compatible P2 inventory report payload."""
    if _compact_json_size(payload) > MAX_INVENTORY_REPORT_BYTES:
        raise ProtocolError(VALIDATION_FAILED, "inventory.report payload exceeds its message-size budget")
    collected_at = parse_utc_timestamp(payload.get("collected_at"), "inventory.report collected_at")
    sections: dict[str, dict[str, Any]] = {}
    for name in ("hardware", "system", "network", "agent"):
        value = payload.get(name)
        if not isinstance(value, dict):
            raise ProtocolError(VALIDATION_FAILED, f"inventory.report {name} must be an object")
        sections[name] = value
    _validate_hardware(sections["hardware"])
    _validate_system(sections["system"])
    _validate_network(sections["network"])
    _validate_agent(sections["agent"])
    applications_included = payload.get("applications_included")
    if not isinstance(applications_included, bool):
        raise ProtocolError(VALIDATION_FAILED, "inventory.report applications_included must be a boolean")
    raw_apps = payload.get("applications")
    if not isinstance(raw_apps, list):
        raise ProtocolError(VALIDATION_FAILED, "inventory.report applications must be an array")
    if len(raw_apps) > 2_000:
        raise ProtocolError(VALIDATION_FAILED, "inventory.report has too many applications")
    applications = tuple(_parse_application(raw, index) for index, raw in enumerate(raw_apps))
    package_names = [application.package_name for application in applications]
    if len(package_names) != len(set(package_names)):
        raise ProtocolError(VALIDATION_FAILED, "inventory.report applications contain duplicate package names")
    if not applications_included and applications:
        raise ProtocolError(VALIDATION_FAILED, "inventory.report cannot include applications when applications_included is false")
    unavailable_reason_value = payload.get("applications_unavailable_reason")
    if unavailable_reason_value is not None and (
        not isinstance(unavailable_reason_value, str) or not unavailable_reason_value.strip() or len(unavailable_reason_value) > 4_096
    ):
        raise ProtocolError(VALIDATION_FAILED, "inventory.report applications_unavailable_reason is invalid")
    unavailable_reason = unavailable_reason_value
    if not applications_included and unavailable_reason is None:
        raise ProtocolError(VALIDATION_FAILED, "inventory.report applications_unavailable_reason is required when applications are omitted")
    return InventoryReport(
        collected_at=collected_at,
        hardware=sections["hardware"],
        system=sections["system"],
        network=sections["network"],
        agent=sections["agent"],
        applications_included=applications_included,
        applications=applications,
        applications_unavailable_reason=unavailable_reason,
    )


def _parse_application(raw: object, index: int) -> InstalledApplication:
    if not isinstance(raw, dict):
        raise ProtocolError(VALIDATION_FAILED, f"inventory.report applications[{index}] must be an object")
    package_name = raw.get("package_name")
    if not isinstance(package_name, str) or not package_name.strip() or len(package_name) > 255:
        raise ProtocolError(VALIDATION_FAILED, f"inventory.report applications[{index}].package_name is invalid")
    version_code = raw.get("version_code")
    if version_code is not None and (isinstance(version_code, bool) or not isinstance(version_code, int) or version_code < 0):
        raise ProtocolError(VALIDATION_FAILED, f"inventory.report applications[{index}].version_code is invalid")
    is_system_app = raw.get("is_system_app")
    if is_system_app is not None and not isinstance(is_system_app, bool):
        raise ProtocolError(VALIDATION_FAILED, f"inventory.report applications[{index}].is_system_app is invalid")
    return InstalledApplication(
        package_name=package_name.strip(),
        app_name=_optional_string(raw.get("app_name"), index, "app_name"),
        version_name=_optional_string(raw.get("version_name"), index, "version_name"),
        version_code=version_code,
        is_system_app=is_system_app,
        first_install_at=_optional_timestamp(raw.get("first_install_at"), index, "first_install_at"),
        last_update_at=_optional_timestamp(raw.get("last_update_at"), index, "last_update_at"),
        unavailable_reason=_optional_string(raw.get("unavailable_reason"), index, "unavailable_reason"),
    )


def _optional_string(value: object, index: int, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > 4_096:
        raise ProtocolError(VALIDATION_FAILED, f"inventory.report applications[{index}].{field_name} is invalid")
    return value


def _optional_timestamp(value: object, index: int, field_name: str) -> str | None:
    return None if value is None else parse_utc_timestamp(value, f"inventory.report applications[{index}].{field_name}")


def _compact_json_size(value: dict[str, Any]) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except (TypeError, ValueError) as exc:
        raise ProtocolError(VALIDATION_FAILED, "inventory.report must contain JSON values") from exc


def _validate_hardware(section: dict[str, Any]) -> None:
    for field_name in ("brand", "manufacturer", "model", "device_code"):
        _required_string(section, field_name, "hardware")
    _required_string_list(section, "cpu_abis", "hardware", maximum=16)
    _required_integer(section, "cpu_core_count", "hardware", minimum=1)
    for field_name in ("total_memory_bytes", "storage_total_bytes", "storage_available_bytes"):
        _required_integer(section, field_name, "hardware", minimum=0)
    _nullable_integer(section, "battery_level_percent", "hardware", minimum=0, maximum=100)
    _nullable_boolean(section, "is_charging", "hardware")


def _validate_system(section: dict[str, Any]) -> None:
    _required_string(section, "android_version", "system")
    _required_integer(section, "api_level", "system", minimum=1)
    _nullable_string(section, "security_patch", "system")
    for field_name in ("build_display", "build_incremental", "timezone", "language"):
        _required_string(section, field_name, "system")


def _validate_network(section: dict[str, Any]) -> None:
    connection_type = _required_string(section, "connection_type", "network")
    if connection_type not in {"wifi", "cellular", "ethernet", "none", "other", "unavailable"}:
        raise ProtocolError(VALIDATION_FAILED, "inventory.report network.connection_type is invalid")
    _nullable_string(section, "local_ip", "network")
    _nullable_string(section, "wifi_ssid", "network")
    _nullable_integer(section, "signal_level", "network", minimum=-127, maximum=0)


def _validate_agent(section: dict[str, Any]) -> None:
    _required_string(section, "package_name", "agent")
    _required_string(section, "version_name", "agent")
    _required_integer(section, "version_code", "agent", minimum=0)
    protocol_version = _required_integer(section, "protocol_version", "agent", minimum=1)
    if protocol_version != 1:
        raise ProtocolError(VALIDATION_FAILED, "inventory.report agent.protocol_version is unsupported")
    parse_utc_timestamp(section.get("last_started_at"), "inventory.report agent.last_started_at")
    _required_string_list(section, "capabilities", "agent", maximum=64)
    permissions = section.get("permission_status")
    if not isinstance(permissions, dict):
        raise ProtocolError(VALIDATION_FAILED, "inventory.report agent.permission_status must be an object")
    for field_name in ("accessibility", "notifications", "unknown_sources_install", "battery_optimization_ignored"):
        if not isinstance(permissions.get(field_name), bool):
            raise ProtocolError(VALIDATION_FAILED, f"inventory.report agent.permission_status.{field_name} must be a boolean")


def _required_string(section: dict[str, Any], field_name: str, section_name: str) -> str:
    value = section.get(field_name)
    if not isinstance(value, str) or not value.strip() or len(value) > 4_096:
        raise ProtocolError(VALIDATION_FAILED, f"inventory.report {section_name}.{field_name} is invalid")
    return value


def _nullable_string(section: dict[str, Any], field_name: str, section_name: str) -> str | None:
    value = section.get(field_name)
    if value is None:
        _required_string(section, f"{field_name}_unavailable_reason", section_name)
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > 4_096:
        raise ProtocolError(VALIDATION_FAILED, f"inventory.report {section_name}.{field_name} is invalid")
    return value


def _required_integer(section: dict[str, Any], field_name: str, section_name: str, minimum: int) -> int:
    value = section.get(field_name)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ProtocolError(VALIDATION_FAILED, f"inventory.report {section_name}.{field_name} is invalid")
    return value


def _nullable_integer(
    section: dict[str, Any], field_name: str, section_name: str, minimum: int, maximum: int | None = None
) -> int | None:
    value = section.get(field_name)
    if value is None:
        _required_string(section, f"{field_name}_unavailable_reason", section_name)
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum or (maximum is not None and value > maximum):
        raise ProtocolError(VALIDATION_FAILED, f"inventory.report {section_name}.{field_name} is invalid")
    return value


def _nullable_boolean(section: dict[str, Any], field_name: str, section_name: str) -> bool | None:
    value = section.get(field_name)
    if value is None:
        _required_string(section, f"{field_name}_unavailable_reason", section_name)
        return None
    if not isinstance(value, bool):
        raise ProtocolError(VALIDATION_FAILED, f"inventory.report {section_name}.{field_name} must be a boolean")
    return value


def _required_string_list(section: dict[str, Any], field_name: str, section_name: str, maximum: int) -> list[str]:
    value = section.get(field_name)
    if not isinstance(value, list) or len(value) > maximum or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ProtocolError(VALIDATION_FAILED, f"inventory.report {section_name}.{field_name} is invalid")
    if len(value) != len(set(value)):
        raise ProtocolError(VALIDATION_FAILED, f"inventory.report {section_name}.{field_name} contains duplicates")
    return value


class InventoryService:
    def __init__(self, database: Database, collection_sender: CollectionSender | None = None) -> None:
        self.database = database
        self.collection_sender = collection_sender

    def set_collection_sender(self, collection_sender: CollectionSender) -> None:
        self.collection_sender = collection_sender

    async def ingest(self, device_id: str, report: InventoryReport) -> InventoryIngestResult:
        """Persist one report and its current application view atomically."""
        result = await self.database.transaction(lambda connection: self._store_report(connection, device_id, report))
        logger.info(
            "inventory snapshot stored: device_id={}, snapshot_id={}, applications={}, added={}, removed={}, changed={}",
            device_id,
            result.snapshot_id,
            len(report.applications),
            result.application_changes.added,
            result.application_changes.removed,
            result.application_changes.changed,
        )
        return result

    async def request_collection(self, device_id: str, include_apps: bool = True) -> str:
        if self.collection_sender is None:
            raise ProtocolError(DEVICE_OFFLINE, "inventory collection transport is unavailable")
        request_id = await self.collection_sender(device_id, include_apps)
        if request_id is None:
            raise ProtocolError(DEVICE_OFFLINE, "device is offline; inventory collection was not sent")
        await self.database.execute(
            """INSERT INTO audit_events
               (event_id, request_id, actor, action, target, result, details_json, occurred_at)
               VALUES (?, ?, 'local_operator', 'inventory.collect', ?, 'dispatched', ?, ?)""",
            (str(uuid4()), request_id, device_id, json.dumps({"include_apps": include_apps}), utc_iso()),
        )
        return request_id

    async def latest_snapshot(self, device_id: str) -> DeviceSnapshot | None:
        row = await self.database.fetchone(
            """SELECT snapshot_id, collected_at, hardware_json, system_json, network_json, agent_json,
                      applications_json, applications_included, applications_unavailable_reason, content_hash
               FROM device_snapshots WHERE device_id=? ORDER BY collected_at DESC, created_at DESC, rowid DESC LIMIT 1""",
            (device_id,),
        )
        return self._snapshot_from_row(row) if row is not None else None

    async def latest_application_changes(self, device_id: str) -> ApplicationChanges:
        rows = await self.database.fetchall(
            """SELECT applications_json, applications_included FROM device_snapshots
               WHERE device_id=? ORDER BY collected_at DESC, created_at DESC, rowid DESC LIMIT 2""",
            (device_id,),
        )
        if not rows or len(rows) == 1:
            return ApplicationChanges(0, 0, 0, False)
        current, previous = rows
        if not current["applications_included"] or not previous["applications_included"]:
            return ApplicationChanges(0, 0, 0, False)
        current_apps = {item["package_name"]: item for item in json.loads(current["applications_json"])}
        previous_apps = {item["package_name"]: item for item in json.loads(previous["applications_json"])}
        added = len(current_apps.keys() - previous_apps.keys())
        removed = len(previous_apps.keys() - current_apps.keys())
        changed = sum(
            _app_signature(current_apps[name]) != _app_signature(previous_apps[name])
            for name in current_apps.keys() & previous_apps.keys()
        )
        return ApplicationChanges(added, removed, changed, True)

    def _store_report(self, connection: sqlite3.Connection, device_id: str, report: InventoryReport) -> InventoryIngestResult:
        if connection.execute("SELECT 1 FROM devices WHERE device_id=?", (device_id,)).fetchone() is None:
            raise ProtocolError(VALIDATION_FAILED, "inventory report device does not exist")
        previous_snapshot_exists = connection.execute(
            "SELECT 1 FROM device_snapshots WHERE device_id=? LIMIT 1", (device_id,)
        ).fetchone() is not None
        now = utc_iso()
        snapshot_id = str(uuid4())
        canonical_json = report.canonical_json()
        content_hash = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
        previous_apps = {
            row["package_name"]: dict(row)
            for row in connection.execute(
                "SELECT package_name, app_name, version_name, version_code, is_system_app, first_install_at, last_update_at, unavailable_reason FROM installed_apps WHERE device_id=? AND is_present=1",
                (device_id,),
            ).fetchall()
        }
        incoming_apps = {application.package_name: application for application in report.applications}
        if report.applications_included:
            added = len(incoming_apps.keys() - previous_apps.keys())
            removed = len(previous_apps.keys() - incoming_apps.keys())
            changed = sum(
                _app_signature(asdict(application)) != _app_signature(previous_apps[package_name])
                for package_name, application in incoming_apps.items()
                if package_name in previous_apps
            )
            changes = ApplicationChanges(added, removed, changed, previous_snapshot_exists)
        else:
            changes = ApplicationChanges(0, 0, 0, False)
        connection.execute(
            """INSERT INTO device_snapshots
               (snapshot_id, device_id, collected_at, hardware_json, system_json, network_json, agent_json,
                applications_json, applications_included, applications_unavailable_reason, content_hash, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                snapshot_id,
                device_id,
                report.collected_at,
                json.dumps(report.hardware, ensure_ascii=False, sort_keys=True),
                json.dumps(report.system, ensure_ascii=False, sort_keys=True),
                json.dumps(report.network, ensure_ascii=False, sort_keys=True),
                json.dumps(report.agent, ensure_ascii=False, sort_keys=True),
                json.dumps([asdict(application) for application in report.applications], ensure_ascii=False, sort_keys=True),
                int(report.applications_included),
                report.applications_unavailable_reason,
                content_hash,
                now,
                now,
            ),
        )
        if report.applications_included:
            connection.execute(
                "UPDATE installed_apps SET is_present=0, updated_at=? WHERE device_id=? AND is_present=1",
                (now, device_id),
            )
            for application in report.applications:
                connection.execute(
                    """INSERT INTO installed_apps
                       (device_id, package_name, app_name, version_name, version_code, is_system_app,
                        first_install_at, last_update_at, first_seen_at, last_seen_at, last_snapshot_id,
                        is_present, unavailable_reason, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                       ON CONFLICT(device_id, package_name) DO UPDATE SET
                         app_name=excluded.app_name, version_name=excluded.version_name,
                         version_code=excluded.version_code, is_system_app=excluded.is_system_app,
                         first_install_at=excluded.first_install_at, last_update_at=excluded.last_update_at,
                         last_seen_at=excluded.last_seen_at, last_snapshot_id=excluded.last_snapshot_id,
                         is_present=1, unavailable_reason=excluded.unavailable_reason,
                         updated_at=excluded.updated_at""",
                    (
                        device_id,
                        application.package_name,
                        application.app_name,
                        application.version_name,
                        application.version_code,
                        None if application.is_system_app is None else int(application.is_system_app),
                        application.first_install_at,
                        application.last_update_at,
                        now,
                        report.collected_at,
                        snapshot_id,
                        application.unavailable_reason,
                        now,
                        now,
                    ),
                )
        brand = report.hardware.get("brand")
        model = report.hardware.get("model")
        if isinstance(brand, str) or isinstance(model, str):
            connection.execute(
                """UPDATE devices
                   SET brand=COALESCE(?, brand), model=COALESCE(?, model), updated_at=?
                   WHERE device_id=?""",
                (brand if isinstance(brand, str) else None, model if isinstance(model, str) else None, now, device_id),
            )
        return InventoryIngestResult(snapshot_id, content_hash, changes)

    @staticmethod
    def _snapshot_from_row(row: dict[str, Any]) -> DeviceSnapshot:
        applications = json.loads(row["applications_json"])
        return DeviceSnapshot(
            snapshot_id=row["snapshot_id"],
            collected_at=row["collected_at"],
            hardware=json.loads(row["hardware_json"]),
            system=json.loads(row["system_json"]),
            network=json.loads(row["network_json"]),
            agent=json.loads(row["agent_json"]),
            applications_included=bool(row["applications_included"]),
            application_count=len(applications),
            applications_unavailable_reason=row["applications_unavailable_reason"],
            content_hash=row["content_hash"],
        )


def _app_signature(app: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(
        app.get(name)
        for name in ("app_name", "version_name", "version_code", "is_system_app", "first_install_at", "last_update_at", "unavailable_reason")
    )
