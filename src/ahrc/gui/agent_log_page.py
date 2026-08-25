"""P2-C GUI for querying persisted, structured Android Agent logs."""

from __future__ import annotations

import asyncio
import json

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qasync import asyncSlot

from ..agent_logs import AgentLogService, StoredAgentLog
from ..device_events import DeviceStateChanged, DeviceStateEvents
from ..services import DeviceQueryService


class AgentLogPage(QWidget):
    """Read-only log view backed by the PC's P2-C SQLite event store."""

    def __init__(self, device_queries: DeviceQueryService, log_service: AgentLogService, device_events: DeviceStateEvents) -> None:
        super().__init__()
        self.device_queries = device_queries
        self.log_service = log_service
        self._unsubscribe = device_events.subscribe(self._on_device_state_changed)

        self.device_selector = QComboBox()
        self.level_selector = QComboBox()
        self.level_selector.addItem("全部级别", None)
        for level in ("DEBUG", "INFO", "WARNING", "ERROR"):
            self.level_selector.addItem(level, level)
        self.refresh_button = QPushButton("刷新")
        self.status = QLabel("尚未加载")
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["时间", "级别", "组件", "事件", "消息"])
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.details = QPlainTextEdit(readOnly=True)
        self.details.setPlaceholderText("选择一条日志可查看请求 ID、任务 ID 和结构化详情。")
        self._entries: list[StoredAgentLog] = []

        controls = QHBoxLayout()
        controls.addWidget(QLabel("设备"))
        controls.addWidget(self.device_selector, 1)
        controls.addWidget(QLabel("级别"))
        controls.addWidget(self.level_selector)
        controls.addWidget(self.refresh_button)
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.table)
        splitter.addWidget(self.details)
        splitter.setSizes([380, 180])
        layout = QVBoxLayout(self)
        layout.addLayout(controls)
        layout.addWidget(splitter, 1)
        layout.addWidget(self.status)

        self.refresh_button.clicked.connect(self.refresh)
        self.device_selector.currentIndexChanged.connect(lambda _: asyncio.create_task(self._refresh_entries()))
        self.level_selector.currentIndexChanged.connect(lambda _: asyncio.create_task(self._refresh_entries()))
        self.table.itemSelectionChanged.connect(self._show_selected_details)
        self.destroyed.connect(lambda: self._unsubscribe())

    def _on_device_state_changed(self, event: DeviceStateChanged) -> None:
        if event.reason in {"pairing_approved", "pairing_recovered"}:
            asyncio.create_task(self._refresh_devices())

    @asyncSlot()
    async def refresh(self) -> None:
        await self._refresh_devices()
        await self._refresh_entries()

    async def _refresh_devices(self) -> None:
        try:
            selected = self.device_selector.currentData()
            devices = await self.device_queries.list_devices("")
            self.device_selector.blockSignals(True)
            self.device_selector.clear()
            for device in devices:
                self.device_selector.addItem(f"{device.display_name}（{device.status}）", device.device_id)
            index = self.device_selector.findData(selected)
            self.device_selector.setCurrentIndex(index if index >= 0 else (0 if devices else -1))
            self.device_selector.blockSignals(False)
        except Exception as exc:
            self.status.setText(f"加载设备失败：{exc}")

    async def _refresh_entries(self) -> None:
        device_id = self.device_selector.currentData()
        if not isinstance(device_id, str):
            self._entries = []
            self.table.setRowCount(0)
            self.details.clear()
            self.status.setText("暂无可查询设备")
            return
        try:
            self._entries = await self.log_service.list_events(device_id, self.level_selector.currentData())
            self.table.setUpdatesEnabled(False)
            self.table.setRowCount(len(self._entries))
            for row, entry in enumerate(self._entries):
                for column, value in enumerate((entry.occurred_at, entry.level, entry.component, entry.event_code, entry.message)):
                    item = QTableWidgetItem(value)
                    item.setToolTip(value)
                    self.table.setItem(row, column, item)
            self.table.setUpdatesEnabled(True)
            self.details.clear()
            self.status.setText(f"已加载 {len(self._entries)} 条 Agent 日志")
        except Exception as exc:
            self.status.setText(f"读取 Agent 日志失败：{exc}")

    def _show_selected_details(self) -> None:
        selected = self.table.selectionModel().selectedRows()
        if not selected:
            self.details.clear()
            return
        entry = self._entries[selected[0].row()]
        self.details.setPlainText(
            json.dumps(
                {
                    "事件 ID": entry.event_id,
                    "请求 ID": entry.request_id,
                    "任务 ID": entry.task_id,
                    "控制端接收时间": entry.received_at,
                    "详情": entry.details,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
