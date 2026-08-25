"""P1 device list page."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton, QSplitter, QTableView, QVBoxLayout, QWidget
from qasync import asyncSlot
from loguru import logger

from ..services import DeviceQueryService
from ..services import DeviceListItem
from ..device_events import DeviceStateChanged, DeviceStateEvents
from ..pairing import PairingService
from ..inventory import InventoryService
from .models import DeviceTableModel


class DevicePage(QWidget):
    def __init__(
        self,
        device_queries: DeviceQueryService,
        pairing_service: PairingService,
        inventory_service: InventoryService,
        device_events: DeviceStateEvents | None = None,
    ) -> None:
        super().__init__()
        self.device_queries = device_queries
        self.pairing_service = pairing_service
        self.inventory_service = inventory_service
        self.model = DeviceTableModel()
        self._refresh_generation = 0
        self._refresh_in_flight = False
        self._confirmation_dialogs: set[QMessageBox] = set()
        self._unsubscribe_device_events = (device_events or pairing_service.device_events).subscribe(self._on_device_state_changed)

        self.search = QLineEdit(placeholderText="按名称、设备 ID、品牌或型号搜索")
        self.refresh_button = QPushButton("刷新")
        self.revoke_button = QPushButton("撤销并要求重新配对")
        self.collect_button = QPushButton("立即采集")
        self.status_label = QLabel("尚未加载")
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setPlaceholderText("选择设备后显示最新清单快照。")

        controls = QHBoxLayout()
        controls.addWidget(self.search, 1)
        controls.addWidget(self.refresh_button)
        controls.addWidget(self.collect_button)
        controls.addWidget(self.revoke_button)
        layout = QVBoxLayout(self)
        layout.addLayout(controls)
        splitter = QSplitter()
        splitter.setOrientation(Qt.Orientation.Vertical)
        splitter.addWidget(self.table)
        splitter.addWidget(self.details)
        splitter.setSizes([350, 220])
        layout.addWidget(splitter, 1)
        layout.addWidget(self.status_label)

        self.search.returnPressed.connect(self.refresh)
        self.refresh_button.clicked.connect(self.refresh)
        self.revoke_button.clicked.connect(self.revoke_selected)
        self.collect_button.clicked.connect(self.collect_selected)
        self.table.selectionModel().selectionChanged.connect(lambda *_: asyncio.create_task(self._refresh_selected_details()))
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
            self.status_label.setText(f"{self.model.item_count} 台设备")
            await self._refresh_selected_details()
        except Exception as exc:
            logger.exception("could not apply device state event: device_id={}", event.device_id)
            self.status_label.setText(f"加载失败：{exc}")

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

    def collect_selected(self) -> None:
        selected = self.table.selectionModel().selectedRows()
        if not selected:
            self.status_label.setText("请先选择要采集的设备。")
            return
        device = self.model.item_at(selected[0].row())
        if device is not None:
            asyncio.create_task(self._collect_device(device.device_id, device.display_name))

    async def _collect_device(self, device_id: str, display_name: str) -> None:
        self.collect_button.setEnabled(False)
        try:
            request_id = await self.inventory_service.request_collection(device_id)
            self.status_label.setText(f"已向 {display_name} 发送采集请求（{request_id}）。")
        except Exception as exc:
            self.status_label.setText(f"采集请求失败：{exc}")
        finally:
            self.collect_button.setEnabled(True)

    async def _refresh_selected_details(self) -> None:
        selected = self.table.selectionModel().selectedRows()
        if not selected:
            self.details.clear()
            return
        device = self.model.item_at(selected[0].row())
        if device is None:
            self.details.clear()
            return
        snapshot = await self.inventory_service.latest_snapshot(device.device_id)
        if snapshot is None:
            self.details.setPlainText("尚未收到设备清单。点击“立即采集”请求最新数据。")
            return
        changes = await self.inventory_service.latest_application_changes(device.device_id)
        application_change = (
            "首次可比较快照"
            if not changes.comparable
            else f"新增 {changes.added}，移除 {changes.removed}，版本/属性变化 {changes.changed}"
        )
        details = {
            "采集时间": snapshot.collected_at,
            "应用数量": snapshot.application_count if snapshot.applications_included else "本次未采集",
            "应用未采集原因": snapshot.applications_unavailable_reason,
            "应用变化": application_change,
            "硬件": snapshot.hardware,
            "系统": snapshot.system,
            "网络": snapshot.network,
            "Agent": snapshot.agent,
            "内容哈希": snapshot.content_hash,
        }
        self.details.setPlainText(json.dumps(details, ensure_ascii=False, indent=2, sort_keys=True))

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
