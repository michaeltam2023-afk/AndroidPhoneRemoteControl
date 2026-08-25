"""P2-B configuration editor and per-device receipt view."""

from __future__ import annotations

import asyncio
import hashlib
import json

from PySide6.QtWidgets import QComboBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit, QPushButton, QSpinBox, QVBoxLayout, QWidget
from qasync import asyncSlot

from ..configuration import AgentConfiguration, ConfigurationService, canonical_json, parse_config_apply
from ..device_events import DeviceStateChanged, DeviceStateEvents
from ..protocol import utc_iso
from ..services import DeviceQueryService


DEFAULT_PAYLOAD = {
    "heartbeat_seconds": 30,
    "inventory_interval_hours": 24,
    "log_level": "INFO",
    "allowed_script_ids": [],
}


class ConfigurationPage(QWidget):
    def __init__(self, device_queries: DeviceQueryService, configuration_service: ConfigurationService, device_events: DeviceStateEvents) -> None:
        super().__init__()
        self.device_queries = device_queries
        self.configuration_service = configuration_service
        self._unsubscribe = device_events.subscribe(self._on_device_state_changed)
        self._refreshing = False

        self.device_selector = QComboBox()
        self.config_id = QLineEdit("agent-default")
        self.version = QSpinBox()
        self.version.setRange(1, 2_147_483_647)
        self.payload = QPlainTextEdit(json.dumps(DEFAULT_PAYLOAD, ensure_ascii=False, indent=2))
        self.payload.setPlaceholderText("配置 payload（JSON 对象）")
        self.apply_button = QPushButton("下发配置")
        self.refresh_button = QPushButton("刷新")
        self.status = QLabel("尚未加载")
        self.receipt = QPlainTextEdit()
        self.receipt.setReadOnly(True)
        self.receipt.setPlaceholderText("选择设备后显示最近一次配置下发与回执。")

        form = QFormLayout()
        form.addRow("目标设备", self.device_selector)
        form.addRow("配置 ID", self.config_id)
        form.addRow("版本", self.version)
        form.addRow("Payload", self.payload)
        controls = QHBoxLayout()
        controls.addWidget(self.apply_button)
        controls.addWidget(self.refresh_button)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addLayout(controls)
        layout.addWidget(QLabel("最近回执"))
        layout.addWidget(self.receipt, 1)
        layout.addWidget(self.status)

        self.apply_button.clicked.connect(self.apply_selected)
        self.refresh_button.clicked.connect(self.refresh)
        self.device_selector.currentIndexChanged.connect(lambda _: asyncio.create_task(self._refresh_receipt()))
        self.config_id.editingFinished.connect(lambda: asyncio.create_task(self._suggest_next_version()))
        self.destroyed.connect(lambda: self._unsubscribe())

    def _on_device_state_changed(self, event: DeviceStateChanged) -> None:
        asyncio.create_task(self._refresh_after_event(event))

    async def _refresh_after_event(self, event: DeviceStateChanged) -> None:
        if event.reason in {"pairing_approved", "pairing_recovered", "config_updated"}:
            await self._refresh_devices()
        if self.device_selector.currentData() == event.device_id:
            await self._refresh_receipt()

    @asyncSlot()
    async def refresh(self) -> None:
        await self._refresh_devices()
        await self._suggest_next_version()
        await self._refresh_receipt()

    async def _refresh_devices(self) -> None:
        if self._refreshing:
            return
        self._refreshing = True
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
            self.status.setText(f"已加载 {len(devices)} 台设备")
        except Exception as exc:
            self.status.setText(f"加载设备失败：{exc}")
        finally:
            self._refreshing = False

    async def _suggest_next_version(self) -> None:
        try:
            self.version.setValue(await self.configuration_service.next_version(self.config_id.text().strip()))
        except Exception as exc:
            self.status.setText(f"配置 ID 无效：{exc}")

    def apply_selected(self) -> None:
        device_id = self.device_selector.currentData()
        if not isinstance(device_id, str):
            self.status.setText("请先选择目标设备。")
            return
        asyncio.create_task(self._apply(device_id))

    async def _apply(self, device_id: str) -> None:
        self.apply_button.setEnabled(False)
        try:
            value = json.loads(self.payload.toPlainText())
            if not isinstance(value, dict):
                raise ValueError("Payload 必须是 JSON 对象")
            configuration = self._build_configuration(value)
            request_id = await self.configuration_service.dispatch(device_id, configuration)
            self.status.setText(f"已下发 {configuration.config_id} v{configuration.version}（{request_id}）。")
            await self._refresh_receipt()
            await self._suggest_next_version()
        except Exception as exc:
            self.status.setText(f"配置下发失败：{exc}")
        finally:
            self.apply_button.setEnabled(True)

    def _build_configuration(self, payload: dict[str, object]) -> AgentConfiguration:
        payload_hash = hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
        return parse_config_apply(
            {
                "config_id": self.config_id.text().strip(),
                "version": self.version.value(),
                "issued_at": utc_iso(),
                "payload_sha256": payload_hash,
                "payload": payload,
            }
        )

    async def _refresh_receipt(self) -> None:
        device_id = self.device_selector.currentData()
        if not isinstance(device_id, str):
            self.receipt.clear()
            return
        try:
            state = await self.configuration_service.latest_device_state(device_id)
            if state is None:
                self.receipt.setPlainText("尚未向该设备下发配置。")
                return
            self.receipt.setPlainText(
                json.dumps(
                    {
                        "配置": f"{state.config_id} v{state.version}",
                        "状态": state.status,
                        "下发时间": state.sent_at,
                        "应用时间": state.applied_at,
                        "错误码": state.error_code,
                        "错误信息": state.error_message,
                        "内容哈希": state.payload_sha256,
                        "请求 ID": state.request_id,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        except Exception as exc:
            self.receipt.setPlainText(f"读取配置回执失败：{exc}")
