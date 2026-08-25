"""Read models used by the desktop GUI and future API layer."""

from __future__ import annotations

from dataclasses import dataclass

from loguru import logger

from .database import Database


@dataclass(frozen=True, slots=True)
class DeviceListItem:
    device_id: str
    name: str | None
    brand: str | None
    model: str | None
    status: str
    last_online_at: str | None
    current_config_version: int | None

    @property
    def display_name(self) -> str:
        return self.name or self.device_id

    @property
    def device_model(self) -> str:
        return " ".join(part for part in (self.brand, self.model) if part) or "—"


class DeviceQueryService:
    def __init__(self, database: Database) -> None:
        self.database = database

    async def list_devices(self, search: str = "") -> list[DeviceListItem]:
        normalized = search.strip()
        parameters: tuple[str, ...] = ()
        where = ""
        if normalized:
            pattern = f"%{normalized}%"
            where = "WHERE device_id LIKE ? OR COALESCE(name, '') LIKE ? OR COALESCE(brand, '') LIKE ? OR COALESCE(model, '') LIKE ?"
            parameters = (pattern, pattern, pattern, pattern)
        rows = await self.database.fetchall(
            f"""SELECT device_id, name, brand, model, status, last_online_at, current_config_version
                FROM devices {where}
                ORDER BY CASE status WHEN 'online' THEN 0 WHEN 'busy' THEN 1 ELSE 2 END, COALESCE(name, device_id) COLLATE NOCASE""",
            parameters,
        )
        logger.debug("device list queried: search={!r}, count={}", normalized, len(rows))
        return [DeviceListItem(**row) for row in rows]

    async def get_device(self, device_id: str) -> DeviceListItem | None:
        """Return one current device row for an event-driven UI update."""
        row = await self.database.fetchone(
            """SELECT device_id, name, brand, model, status, last_online_at, current_config_version
               FROM devices WHERE device_id=?""",
            (device_id,),
        )
        return DeviceListItem(**row) if row is not None else None
