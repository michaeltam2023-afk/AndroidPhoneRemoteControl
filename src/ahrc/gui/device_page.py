"""P1 device list page."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QTableView, QVBoxLayout, QWidget
from qasync import asyncSlot
from loguru import logger

from ..services import DeviceQueryService
from ..services import DeviceListItem
from ..device_events import DeviceStateChanged, DeviceStateEvents
from ..pairing import PairingService
from .models import DeviceTableModel


class DevicePage(QWidget):
    def __init__(
        self,
        device_queries: DeviceQueryService,
        pairing_service: PairingService,
        device_events: DeviceStateEvents | None = None,
    ) -> None:
        super().__init__()
        self.device_queries = device_queries
        self.pairing_service = pairing_service
        self.model = DeviceTableModel()
        self._refresh_generation = 0
        self._refresh_in_flight = False
        self._confirmation_dialogs: set[QMessageBox] = set()
        self._unsubscribe_device_events = (device_events or pairing_service.device_events).subscribe(self._on_device_state_changed)

        self.search = QLineEdit(placeholderText="按名称、设备 ID、品牌或型号搜索")
        self.refresh_button = QPushButton("刷新")
        self.revoke_button = QPushButton("撤销并要求重新配对")
        self.status_label = QLabel("尚未加载")
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)

        controls = QHBoxLayout()
        controls.addWidget(self.search, 1)
        controls.addWidget(self.refresh_button)
        controls.addWidget(self.revoke_button)
        layout = QVBoxLayout(self)
        layout.addLayout(controls)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.status_label)

        self.search.returnPressed.connect(self.refresh)
        self.refresh_button.clicked.connect(self.refresh)
        self.revoke_button.clicked.connect(self.revoke_selected)
        self.destroyed.connect(lambda: self._unsubscribe_device_events())

    def _on_device_state_changed(self, event: DeviceStateChanged) -> None:
        """Apply the changed device only; no periodic list polling is used."""
        asyncio.create_task(self._apply_device_state(event))

    async def _apply_device_state(self, event: DeviceStateChanged) -> None:
        try:
            item = await self.device_queries.get_device(event.device_id)
            if item is not None and not self._matches_search(item):
                item = None
            self.model.update_device(item)
            self.status_label.setText(f"{self.model.item_count} å°è®¾å¤‡")
        except Exception as exc:
            logger.exception("could not apply device state event: device_id={}", event.device_id)
            self.status_label.setText(f"åŠ è½½å¤±è´¥ï¼š{exc}")

    def _matches_search(self, item: DeviceListItem) -> bool:
        search = self.search.text().strip().casefold()
        if not search:
            return True
        return search in " ".join(
            value.casefold()
            for value in (item.device_id, item.name or "", item.brand or "", item.model or "")
        )

    def revoke_selected(self) -> None:
        selected = self.table.selectionModel().selectedRows()
        if not selected:
            self.status_label.setText("请先选择要撤销的设备。")
            return
        device = self.model.item_at(selected[0].row())
        if device is None:
            self.status_label.setText("所选设备已不在列表中。")
            return
        self._confirm(
            "撤销设备授权",
            "撤销后，该设备的旧凭据立即失效；需要扫描新的配对码并经批准后才能重新连接。设备历史会被保留。是否继续？",
            lambda: asyncio.create_task(self._revoke_device(device.device_id, device.display_name)),
        )

    async def _revoke_device(self, device_id: str, display_name: str) -> None:
        self.revoke_button.setEnabled(False)
        try:
            logger.info("operator requested device revocation: device_id={}", device_id)
            await self.pairing_service.revoke_device(device_id)
            self.status_label.setText(f"已撤销 {display_name}；请生成新配对码让设备重新扫码。")
            await self._refresh()
        except Exception as exc:
            self.status_label.setText(f"撤销失败：{exc}")
        finally:
            self.revoke_button.setEnabled(True)

    @asyncSlot()
    async def refresh(self) -> None:
        await self._refresh()

    async def _refresh(self) -> None:
        if self._refresh_in_flight:
            return
        self._refresh_in_flight = True
        self._refresh_generation += 1
        generation = self._refresh_generation
        self.refresh_button.setEnabled(False)
        try:
            items = await self.device_queries.list_devices(self.search.text())
            if generation != self._refresh_generation:
                return
            self.model.update_items(items)
            self.status_label.setText(f"{len(items)} 台设备")
        except Exception as exc:
            self.status_label.setText(f"加载失败：{exc}")
        finally:
            if generation == self._refresh_generation:
                self.refresh_button.setEnabled(True)
            self._refresh_in_flight = False

    def _confirm(self, title: str, message: str, on_accept: Callable[[], None]) -> None:
        dialog = QMessageBox(QMessageBox.Icon.Question, title, message, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, self)
        dialog.setDefaultButton(QMessageBox.StandardButton.No)
        self._confirmation_dialogs.add(dialog)

        def clicked(button: QPushButton) -> None:
            if dialog.standardButton(button) == QMessageBox.StandardButton.Yes:
                on_accept()

        dialog.buttonClicked.connect(clicked)
        dialog.finished.connect(lambda _: self._confirmation_dialogs.discard(dialog))
        dialog.open()
