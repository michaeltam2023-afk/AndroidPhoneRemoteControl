"""P3-A APK artifact import and inspection page."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFileDialog,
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

from ..artifacts import ArtifactRecord, ArtifactService


class ArtifactPage(QWidget):
    """Imports only operator-selected APKs into the local content-addressed store."""

    def __init__(self, artifacts: ArtifactService) -> None:
        super().__init__()
        self.artifacts = artifacts
        self.import_button = QPushButton("导入 APK")
        self.refresh_button = QPushButton("刷新")
        self.status = QLabel("尚未加载")
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["应用", "包名", "版本", "签名证书", "内容哈希", "大小"])
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.details = QPlainTextEdit(readOnly=True)
        self.details.setPlaceholderText("选择 APK 可查看完整哈希、受控存储路径与解析元数据。")
        self._records: list[ArtifactRecord] = []

        controls = QHBoxLayout()
        controls.addWidget(self.import_button)
        controls.addWidget(self.refresh_button)
        controls.addStretch()
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.table)
        splitter.addWidget(self.details)
        splitter.setSizes([380, 180])
        layout = QVBoxLayout(self)
        layout.addLayout(controls)
        layout.addWidget(splitter, 1)
        layout.addWidget(self.status)

        self.import_button.clicked.connect(self.choose_and_import)
        self.refresh_button.clicked.connect(self.refresh)
        self.table.itemSelectionChanged.connect(self._show_selected_details)

    def choose_and_import(self) -> None:
        filename, _ = QFileDialog.getOpenFileName(self, "选择 APK", "", "Android 安装包 (*.apk);;所有文件 (*)")
        if filename:
            asyncio.create_task(self._import(Path(filename)))

    @asyncSlot()
    async def refresh(self) -> None:
        try:
            self._records = await self.artifacts.list_artifacts("apk")
            self.table.setUpdatesEnabled(False)
            self.table.setRowCount(len(self._records))
            for row, artifact in enumerate(self._records):
                values = (
                    artifact.metadata.application_label or "—",
                    artifact.metadata.package_name,
                    f"{artifact.metadata.version_name} ({artifact.metadata.version_code})",
                    artifact.metadata.certificate_sha256[:16] + "…",
                    artifact.sha256[:16] + "…",
                    _format_bytes(artifact.size_bytes),
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setToolTip(value)
                    self.table.setItem(row, column, item)
            self.table.setUpdatesEnabled(True)
            self.details.clear()
            self.status.setText(f"已加载 {len(self._records)} 个 APK 制品")
        except Exception as exc:
            self.status.setText(f"读取 APK 制品失败：{exc}")

    async def _import(self, path: Path) -> None:
        self.import_button.setEnabled(False)
        self.status.setText(f"正在导入 {path.name}…")
        try:
            artifact = await self.artifacts.import_apk(path)
            await self.refresh()
            self.status.setText(f"已导入 {artifact.metadata.package_name} {artifact.metadata.version_name}。")
        except Exception as exc:
            self.status.setText(f"导入 APK 失败：{exc}")
        finally:
            self.import_button.setEnabled(True)

    def _show_selected_details(self) -> None:
        selected = self.table.selectionModel().selectedRows()
        if not selected:
            self.details.clear()
            return
        artifact = self._records[selected[0].row()]
        self.details.setPlainText(
            json.dumps(
                {
                    "制品 ID": artifact.artifact_id,
                    "状态": artifact.status,
                    "内容 SHA-256": artifact.sha256,
                    "受控相对路径": artifact.relative_path,
                    "大小（字节）": artifact.size_bytes,
                    "导入时间": artifact.created_at,
                    "APK 元数据": {
                        "应用名": artifact.metadata.application_label,
                        "包名": artifact.metadata.package_name,
                        "版本名": artifact.metadata.version_name,
                        "版本号": artifact.metadata.version_code,
                        "签名证书 SHA-256": artifact.metadata.certificate_sha256,
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
        )


def _format_bytes(value: int) -> str:
    if value < 1024:
        return f"{value} B"
    if value < 1024 * 1024:
        return f"{value / 1024:.1f} KiB"
    return f"{value / (1024 * 1024):.1f} MiB"
