"""P1 pairing creation and operator-approval page."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTableView,
    QVBoxLayout,
    QWidget,
)
from qasync import asyncSlot
from loguru import logger

from ..errors import DEVICE_OFFLINE, ProtocolError
from ..pairing import PairingOffer, PairingService, PendingPairing
from .models import PendingPairingTableModel


class PairingPage(QWidget):
    def __init__(self, pairing_service: PairingService, control_plane_url: str = "wss://127.0.0.1:8443", certificate_fingerprint: str = "") -> None:
        super().__init__()
        self.pairing_service = pairing_service
        self.pending_model = PendingPairingTableModel()
        self._confirmation_dialogs: set[QMessageBox] = set()

        self.control_plane_url = QLineEdit(control_plane_url)
        self.certificate_fingerprint = QLineEdit(certificate_fingerprint)
        self.certificate_fingerprint.setPlaceholderText("服务端证书 SHA-256 指纹（64 位十六进制）")
        self.create_button = QPushButton("创建 5 分钟配对码")
        self.offer_text = QPlainTextEdit(readOnly=True)
        self.qr_label = QLabel("创建配对码后显示二维码")
        self.qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pending_table = QTableView()
        self.pending_table.setModel(self.pending_model)
        self.pending_table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.pending_table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self.pending_table.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
        self.pending_table.horizontalHeader().setStretchLastSection(True)
        self.refresh_button = QPushButton("刷新待审核列表")
        self.approve_button = QPushButton("批准")
        self.reject_button = QPushButton("拒绝")
        self.status_label = QLabel()

        form = QFormLayout()
        form.addRow("控制端地址", self.control_plane_url)
        form.addRow("证书指纹", self.certificate_fingerprint)
        form.addRow(self.create_button)
        offer_layout = QHBoxLayout()
        offer_layout.addWidget(self.qr_label, 1)
        offer_layout.addWidget(self.offer_text, 2)
        offer_widget = QWidget()
        offer_widget.setLayout(offer_layout)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.addLayout(form)
        left_layout.addWidget(QLabel("向 Agent 扫描或输入下列配对信息："))
        left_layout.addWidget(offer_widget, 1)

        pending_controls = QHBoxLayout()
        pending_controls.addWidget(self.refresh_button)
        pending_controls.addStretch()
        pending_controls.addWidget(self.reject_button)
        pending_controls.addWidget(self.approve_button)
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.addWidget(QLabel("待审核设备"))
        right_layout.addWidget(self.pending_table, 1)
        right_layout.addLayout(pending_controls)
        right_layout.addWidget(self.status_label)

        splitter = QSplitter()
        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setSizes([500, 650])
        layout = QVBoxLayout(self)
        layout.addWidget(splitter)

        self.create_button.clicked.connect(self.create_offer)
        self.refresh_button.clicked.connect(self.refresh_pending)
        self.approve_button.clicked.connect(self.approve_selected)
        self.reject_button.clicked.connect(self.reject_selected)

    @asyncSlot()
    async def create_offer(self) -> None:
        url = self.control_plane_url.text().strip()
        fingerprint = self.certificate_fingerprint.text().strip().lower()
        if len(fingerprint) != 64 or any(character not in "0123456789abcdef" for character in fingerprint):
            self.status_label.setText("请输入服务端证书的 64 位 SHA-256 十六进制指纹。")
            return
        self.create_button.setEnabled(False)
        try:
            logger.info("operator requested a new pairing offer")
            offer = await self.pairing_service.create_offer(url, fingerprint)
            self._show_offer(offer)
            self.status_label.setText(f"配对码有效至 {offer.expires_at}")
        except Exception as exc:
            self.status_label.setText(f"创建失败：{exc}")
        finally:
            self.create_button.setEnabled(True)

    @asyncSlot()
    async def refresh_pending(self) -> None:
        await self._refresh_pending()

    async def _refresh_pending(self) -> None:
        self.refresh_button.setEnabled(False)
        try:
            items = await self.pairing_service.list_pending()
            self.pending_model.update_items(items)
            self.status_label.setText(f"{len(items)} 台设备等待审核")
        except Exception as exc:
            self.status_label.setText(f"刷新失败：{exc}")
        finally:
            self.refresh_button.setEnabled(True)

    def approve_selected(self) -> None:
        pairing = self._selected_pairing()
        if pairing is None:
            self.status_label.setText("请先选择待审核设备。")
            return
        self._confirm("批准设备", "确认批准此设备并签发设备凭据？", lambda: asyncio.create_task(self._approve(pairing)))

    async def _approve(self, pairing: PendingPairing) -> None:
        try:
            logger.info("operator requested pairing approval: pairing_id={}", pairing.pairing_id)
            provisioned = await self.pairing_service.approve(pairing.pairing_id)
            action = "已恢复" if pairing.is_recovery else "已批准"
            self.status_label.setText(f"{action}设备 {provisioned.device_id}；等待 Agent 完成凭据接收。")
            await self._refresh_pending()
        except Exception as exc:
            if isinstance(exc, ProtocolError) and exc.code == DEVICE_OFFLINE:
                self.status_label.setText("手机配对连接已断开；请让手机重新提交同一配对请求后再批准。")
            else:
                self.status_label.setText(f"批准失败：{exc}")

    def reject_selected(self) -> None:
        pairing = self._selected_pairing()
        if pairing is None:
            self.status_label.setText("请先选择待审核设备。")
            return
        self._confirm("拒绝设备", "确认拒绝此设备的配对请求？", lambda: asyncio.create_task(self._reject(pairing.pairing_id)))

    async def _reject(self, pairing_id: str) -> None:
        try:
            logger.info("operator requested pairing rejection: pairing_id={}", pairing_id)
            await self.pairing_service.reject(pairing_id)
            await self._refresh_pending()
        except Exception as exc:
            self.status_label.setText(f"拒绝失败：{exc}")

    def _selected_pairing(self):
        selection = self.pending_table.selectionModel().selectedRows()
        return self.pending_model.item_at(selection[0].row()) if selection else None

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

    def _show_offer(self, offer: PairingOffer) -> None:
        payload = {
            "control_plane_url": offer.control_plane_url,
            "pairing_id": offer.pairing_id,
            "pairing_secret": offer.secret,
            "certificate_fingerprint": offer.certificate_fingerprint,
            "expires_at": offer.expires_at,
        }
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self.offer_text.setPlainText(encoded)
        try:
            import io
            import qrcode

            image = qrcode.make(encoded)
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
            pixmap = QPixmap()
            pixmap.loadFromData(buffer.getvalue(), "PNG")
            self.qr_label.setPixmap(pixmap.scaled(220, 220, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
        except ImportError:
            self.qr_label.setText("未安装二维码依赖；请复制配对信息。")
