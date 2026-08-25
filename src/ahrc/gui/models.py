"""Incremental Qt models for control-plane read models."""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt

from ..pairing import PendingPairing
from ..services import DeviceListItem


class DeviceTableModel(QAbstractTableModel):
    HEADERS = ("设备", "型号", "状态", "最后在线", "配置版本")

    def __init__(self) -> None:
        super().__init__()
        self._items: list[DeviceListItem] = []

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._items)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self.HEADERS)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return None
        item = self._items[index.row()]
        values = (item.display_name, item.device_model, item.status, item.last_online_at or "—", str(item.current_config_version or "—"))
        return values[index.column()]

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.HEADERS[section]
        return None

    def item_at(self, row: int) -> DeviceListItem | None:
        return self._items[row] if 0 <= row < len(self._items) else None

    @property
    def item_count(self) -> int:
        return len(self._items)

    def update_device(self, item: DeviceListItem | None) -> None:
        """Apply one device event without re-querying or resetting the list."""
        incoming = [current for current in self._items if item is None or current.device_id != item.device_id]
        if item is not None:
            incoming.append(item)
        incoming.sort(key=self._sort_key)
        self.update_items(incoming)

    def update_items(self, items: Sequence[DeviceListItem]) -> None:
        """Apply inserts/removals/data changes without resetting the whole table."""
        incoming = list(items)
        incoming_by_id = {item.device_id: item for item in incoming}
        for row in range(len(self._items) - 1, -1, -1):
            if self._items[row].device_id not in incoming_by_id:
                self.beginRemoveRows(QModelIndex(), row, row)
                self._items.pop(row)
                self.endRemoveRows()
        current_by_id = {item.device_id: item for item in self._items}
        for row, item in enumerate(incoming):
            if item.device_id not in current_by_id:
                self.beginInsertRows(QModelIndex(), row, row)
                self._items.insert(row, item)
                self.endInsertRows()
        existing_by_id = {item.device_id: item for item in self._items}
        changed_ids = {item.device_id for item in incoming if existing_by_id.get(item.device_id) != item}
        if [item.device_id for item in self._items] != [item.device_id for item in incoming]:
            self.layoutAboutToBeChanged.emit()
            self._items = incoming
            self.layoutChanged.emit()
            return
        self._items = incoming
        for row, item in enumerate(incoming):
            if item.device_id in changed_ids:
                self.dataChanged.emit(self.index(row, 0), self.index(row, len(self.HEADERS) - 1))

    @staticmethod
    def _sort_key(item: DeviceListItem) -> tuple[int, str]:
        status_order = {"online": 0, "busy": 1}
        return status_order.get(item.status, 2), item.display_name.casefold()


class PendingPairingTableModel(QAbstractTableModel):
    HEADERS = ("设备", "类型", "能力", "过期时间", "公钥指纹")

    def __init__(self) -> None:
        super().__init__()
        self._items: list[PendingPairing] = []

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._items)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self.HEADERS)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return None
        item = self._items[index.row()]
        recovery_target = item.existing_device_name or item.existing_device_id
        values = (
            " ".join(part for part in (item.brand, item.model) if part) or "未知设备",
            f"恢复现有设备：{recovery_target}" if item.is_recovery else "新设备",
            ", ".join(item.capabilities) or "—",
            item.expires_at,
            item.public_key_fingerprint,
        )
        return values[index.column()]

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.HEADERS[section]
        return None

    def item_at(self, row: int) -> PendingPairing | None:
        return self._items[row] if 0 <= row < len(self._items) else None

    def update_items(self, items: Sequence[PendingPairing]) -> None:
        self.beginResetModel()
        self._items = list(items)
        self.endResetModel()
