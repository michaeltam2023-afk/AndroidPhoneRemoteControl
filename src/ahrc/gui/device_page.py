"""P1 device list page."""

from __future__ import annotations

from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton, QTableView, QVBoxLayout, QWidget
from qasync import asyncSlot

from ..services import DeviceQueryService
from .models import DeviceTableModel


class DevicePage(QWidget):
    def __init__(self, device_queries: DeviceQueryService) -> None:
        super().__init__()
        self.device_queries = device_queries
        self.model = DeviceTableModel()
        self._refresh_generation = 0

        self.search = QLineEdit(placeholderText="按名称、设备 ID、品牌或型号搜索")
        self.refresh_button = QPushButton("刷新")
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
        layout = QVBoxLayout(self)
        layout.addLayout(controls)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.status_label)

        self.search.returnPressed.connect(self.refresh)
        self.refresh_button.clicked.connect(self.refresh)

    @asyncSlot()
    async def refresh(self) -> None:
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
