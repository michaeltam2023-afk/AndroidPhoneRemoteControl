"""P3-B task creation and per-device execution state view."""

from __future__ import annotations

import asyncio
import json

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qasync import asyncSlot

from ..artifacts import ArtifactRecord, ArtifactService
from ..device_events import DeviceStateChanged, DeviceStateEvents
from ..services import DeviceQueryService
from ..task_events import TaskStateChanged, TaskStateEvents
from ..tasking import TaskExecution, TaskService, TaskSummary


class TaskPage(QWidget):
    """Creates system-confirmed uninstall and APK install task executions."""

    def __init__(
        self,
        device_queries: DeviceQueryService,
        task_service: TaskService,
        device_events: DeviceStateEvents,
        task_events: TaskStateEvents,
        artifact_service: ArtifactService | None = None,
    ) -> None:
        super().__init__()
        self.device_queries = device_queries
        self.task_service = task_service
        self.artifact_service = artifact_service
        self._refreshing = False
        self._device_unsubscribe = device_events.subscribe(self._on_device_state_changed)
        self._task_unsubscribe = task_events.subscribe(self._on_task_state_changed)
        self._summaries: list[TaskSummary] = []

        self.device_table = QTableWidget(0, 3)
        self.device_table.setHorizontalHeaderLabels(["目标", "设备", "状态"])
        self.device_table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.device_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.device_table.horizontalHeader().setStretchLastSection(True)
        self.package_name = QLineEdit()
        self.package_name.setPlaceholderText("例如 com.example.app")
        self.task_kind = QComboBox()
        self.task_kind.addItem("卸载应用", "app.uninstall")
        self.task_kind.addItem("安装已导入 APK", "app.install")
        self.artifact_selector = QComboBox()
        self.artifact_selector.setPlaceholderText("请选择已导入且就绪的 APK")
        self._artifacts: list[ArtifactRecord] = []
        self.timeout_seconds = QSpinBox()
        self.timeout_seconds.setRange(30, 3_600)
        self.timeout_seconds.setValue(600)
        self.create_button = QPushButton("创建卸载任务")
        self.refresh_button = QPushButton("刷新")
        self.status = QLabel("尚未加载")

        self.task_table = QTableWidget(0, 7)
        self.task_table.setHorizontalHeaderLabels(["类型", "包名", "状态", "目标", "成功", "失败", "创建时间"])
        self.task_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.task_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.task_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.task_table.setAlternatingRowColors(True)
        self.task_table.horizontalHeader().setStretchLastSection(True)
        self.details = QPlainTextEdit(readOnly=True)
        self.details.setPlaceholderText("选择任务可查看每台设备的投递、系统确认和完成状态。")

        form = QFormLayout()
        form.addRow("目标设备（仅在线）", self.device_table)
        form.addRow("操作", self.task_kind)
        self.package_label = QLabel("卸载包名")
        form.addRow(self.package_label, self.package_name)
        self.artifact_label = QLabel("安装 APK")
        form.addRow(self.artifact_label, self.artifact_selector)
        form.addRow("超时（秒）", self.timeout_seconds)
        controls = QHBoxLayout()
        controls.addWidget(self.create_button)
        controls.addWidget(self.refresh_button)
        controls.addStretch()
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.task_table)
        splitter.addWidget(self.details)
        splitter.setSizes([320, 190])
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("安装和卸载均必须在每台设备上经 Android 系统界面确认；不会尝试静默操作。"))
        layout.addLayout(form)
        layout.addWidget(QLabel("任务执行记录"))
        layout.addLayout(controls)
        layout.addWidget(splitter, 1)
        layout.addWidget(self.status)

        self.create_button.clicked.connect(self.create_task)
        self.refresh_button.clicked.connect(self.refresh)
        self.task_table.itemSelectionChanged.connect(lambda: asyncio.create_task(self._show_selected_details()))
        self.destroyed.connect(lambda: self._unsubscribe())
        self.task_kind.currentIndexChanged.connect(self._update_operation_fields)
        self._update_operation_fields()

    def _unsubscribe(self) -> None:
        self._device_unsubscribe()
        self._task_unsubscribe()

    def _on_device_state_changed(self, event: DeviceStateChanged) -> None:
        if event.reason in {"pairing_approved", "pairing_recovered", "session_connected", "websocket_closed", "gateway_restarted"}:
            asyncio.create_task(self._refresh_devices())

    def _on_task_state_changed(self, _: TaskStateChanged) -> None:
        asyncio.create_task(self._refresh_tasks())

    @asyncSlot()
    async def refresh(self) -> None:
        await self._refresh_devices()
        await self._refresh_artifacts()
        await self._refresh_tasks()

    def _update_operation_fields(self) -> None:
        install = self._selected_kind() == "app.install"
        self.package_label.setVisible(not install)
        self.package_name.setVisible(not install)
        self.artifact_label.setVisible(install)
        self.artifact_selector.setVisible(install)
        self.create_button.setText("创建安装任务" if install else "创建卸载任务")

    def _selected_kind(self) -> str:
        value = self.task_kind.currentData()
        return value if isinstance(value, str) else "app.uninstall"

    async def _refresh_devices(self) -> None:
        if self._refreshing:
            return
        self._refreshing = True
        try:
            devices = await self.device_queries.list_devices("")
            self.device_table.setUpdatesEnabled(False)
            self.device_table.setRowCount(0)
            for device in devices:
                row = self.device_table.rowCount()
                self.device_table.insertRow(row)
                selected = QTableWidgetItem()
                selected.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
                selected.setCheckState(Qt.CheckState.Unchecked)
                selected.setData(Qt.ItemDataRole.UserRole, device.device_id)
                if device.status != "online":
                    selected.setFlags(Qt.ItemFlag.NoItemFlags)
                    selected.setToolTip("设备离线，任务会保持在队列中；请待其上线后再创建。")
                self.device_table.setItem(row, 0, selected)
                self.device_table.setItem(row, 1, QTableWidgetItem(device.display_name))
                self.device_table.setItem(row, 2, QTableWidgetItem(device.status))
            self.device_table.setUpdatesEnabled(True)
        except Exception as exc:
            self.status.setText(f"加载任务目标失败：{exc}")
        finally:
            self._refreshing = False

    async def _refresh_artifacts(self) -> None:
        if self.artifact_service is None:
            self.artifact_selector.clear()
            self.artifact_selector.addItem("APK 制品服务未配置", None)
            return
        try:
            current = self.artifact_selector.currentData()
            self._artifacts = await self.artifact_service.list_artifacts("apk")
            self.artifact_selector.blockSignals(True)
            self.artifact_selector.clear()
            ready = [item for item in self._artifacts if item.status == "ready"]
            if not ready:
                self.artifact_selector.addItem("暂无可安装的已导入 APK", None)
            for artifact in ready:
                label = artifact.metadata.application_label or artifact.metadata.package_name
                self.artifact_selector.addItem(
                    f"{label} · {artifact.metadata.package_name} · {artifact.metadata.version_name} ({artifact.metadata.version_code})",
                    artifact.artifact_id,
                )
            index = self.artifact_selector.findData(current)
            if index >= 0:
                self.artifact_selector.setCurrentIndex(index)
            self.artifact_selector.blockSignals(False)
        except Exception as exc:
            self.status.setText(f"加载 APK 制品失败：{exc}")

    async def _refresh_tasks(self) -> None:
        try:
            self._summaries = await self.task_service.list_summaries()
            self.task_table.setUpdatesEnabled(False)
            self.task_table.setRowCount(len(self._summaries))
            for row, task in enumerate(self._summaries):
                values = (
                    task.kind,
                    self._task_target_text(task),
                    task.status,
                    str(task.total_count),
                    str(task.succeeded_count),
                    str(task.failed_count + task.cancelled_count),
                    task.created_at,
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setToolTip(value)
                    if column == 0:
                        item.setData(Qt.ItemDataRole.UserRole, task.task_id)
                    self.task_table.setItem(row, column, item)
            self.task_table.setUpdatesEnabled(True)
            self.status.setText(f"已加载 {len(self._summaries)} 个任务")
        except Exception as exc:
            self.status.setText(f"加载任务记录失败：{exc}")

    @staticmethod
    def _task_target_text(task: TaskSummary) -> str:
        package_name = str(task.parameters.get("package_name", "—"))
        if task.kind == "app.install":
            return f"{package_name} {task.parameters.get('version_name', '—')} ({task.parameters.get('version_code', '—')})"
        return package_name

    def create_task(self) -> None:
        if self._selected_kind() == "app.install":
            self.create_install()
        else:
            self.create_uninstall()

    def _selected_device_ids(self) -> list[str]:
        device_ids = [
            item.data(Qt.ItemDataRole.UserRole)
            for row in range(self.device_table.rowCount())
            if (item := self.device_table.item(row, 0)) is not None and item.checkState() == Qt.CheckState.Checked
        ]
        return [item for item in device_ids if isinstance(item, str)]

    def _selected_device_names(self) -> list[str]:
        return [
            self.device_table.item(row, 1).text()
            for row in range(self.device_table.rowCount())
            if self.device_table.item(row, 0).checkState() == Qt.CheckState.Checked
        ]

    def create_uninstall(self) -> None:
        device_ids = self._selected_device_ids()
        package_name = self.package_name.text().strip()
        if not device_ids:
            self.status.setText("请至少选择一台在线设备。")
            return
        if not package_name:
            self.status.setText("请输入要卸载的包名。")
            return
        names = self._selected_device_names()
        answer = QMessageBox.question(
            self,
            "确认创建卸载任务",
            f"将在 {len(device_ids)} 台设备上请求卸载：\n{package_name}\n\n目标设备：{', '.join(names)}\n\n每台设备仍需人工在 Android 系统卸载界面确认。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            asyncio.create_task(self._create_uninstall(device_ids, package_name))

    def create_install(self) -> None:
        device_ids = self._selected_device_ids()
        artifact_id = self.artifact_selector.currentData()
        if not device_ids:
            self.status.setText("请至少选择一台在线设备。")
            return
        artifact = next((item for item in self._artifacts if item.artifact_id == artifact_id), None)
        if artifact is None:
            self.status.setText("请选择一个已导入且状态为就绪的 APK。")
            return
        names = self._selected_device_names()
        answer = QMessageBox.question(
            self,
            "确认创建安装任务",
            "将在 {count} 台设备上交付并请求安装：\n{package_name}\n版本：{version_name} ({version_code})\nSHA-256：{sha}\n\n"
            "目标设备：{devices}\n\nAPK 会先在设备私有目录中完成 SHA-256 与大小校验；每台设备仍需人工在 Android 系统安装界面确认。".format(
                count=len(device_ids), package_name=artifact.metadata.package_name, version_name=artifact.metadata.version_name,
                version_code=artifact.metadata.version_code, sha=artifact.sha256, devices=", ".join(names),
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            asyncio.create_task(self._create_install(device_ids, artifact.artifact_id))

    async def _create_uninstall(self, device_ids: list[str], package_name: str) -> None:
        self.create_button.setEnabled(False)
        try:
            summary = await self.task_service.create_app_uninstall(device_ids, package_name, self.timeout_seconds.value())
            self.status.setText(f"已创建卸载任务 {summary.task_id}，目标 {summary.total_count} 台设备。")
            await self._refresh_tasks()
        except Exception as exc:
            self.status.setText(f"创建卸载任务失败：{exc}")
        finally:
            self.create_button.setEnabled(True)

    async def _create_install(self, device_ids: list[str], artifact_id: str) -> None:
        self.create_button.setEnabled(False)
        try:
            summary = await self.task_service.create_app_install(device_ids, artifact_id, self.timeout_seconds.value())
            self.status.setText(f"已创建安装任务 {summary.task_id}，目标 {summary.total_count} 台设备。")
            await self._refresh_tasks()
        except Exception as exc:
            self.status.setText(f"创建安装任务失败：{exc}")
        finally:
            self.create_button.setEnabled(True)

    async def _show_selected_details(self) -> None:
        selected = self.task_table.selectionModel().selectedRows()
        if not selected:
            self.details.clear()
            return
        task_id = self.task_table.item(selected[0].row(), 0).data(Qt.ItemDataRole.UserRole)
        if not isinstance(task_id, str):
            return
        try:
            executions = await self.task_service.execution_details(task_id)
            self.details.setPlainText(json.dumps(_details_payload(executions), ensure_ascii=False, indent=2))
        except Exception as exc:
            self.details.setPlainText(f"读取任务详情失败：{exc}")


def _details_payload(executions: list[TaskExecution]) -> dict[str, object]:
    return {
        "执行实例": [
            {
                "设备 ID": item.device_id,
                "状态": item.status,
                "尝试次数": item.attempt_count,
                "投递时间": item.dispatched_at,
                "接受时间": item.accepted_at,
                "开始时间": item.started_at,
                "完成时间": item.finished_at,
                "错误码": item.error_code,
                "错误信息": item.error_message,
                "结果": item.result,
                "执行 ID": item.execution_id,
            }
            for item in executions
        ]
    }
