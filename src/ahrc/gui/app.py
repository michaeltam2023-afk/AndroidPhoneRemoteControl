"""Desktop application entry point using one Qt + asyncio event loop."""

from __future__ import annotations

import argparse
import asyncio
import sys
import tomllib
from pathlib import Path
from typing import Callable

from loguru import logger
from PySide6.QtCore import Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QMainWindow, QSplitter, QTabWidget, QVBoxLayout, QWidget
from qasync import QEventLoop

from ..agent_logs import AgentLogService
from ..artifacts import ArtifactService
from ..certificates import CertificateStore
from ..configuration import ConfigurationService
from ..control import ControlCore
from ..database import Database
from ..device_events import DeviceStateEvents
from ..gateway import WebSocketGateway, _build_tls_context
from ..inventory import InventoryService
from ..logging_config import LoggingConfig, add_ui_log_sink, configure_logging, load_logging_config
from ..pairing import PairingService
from ..provisioning import ProvisioningBroker
from ..services import DeviceQueryService
from ..task_events import TaskStateEvents
from ..tasking import TaskService
from .device_page import DevicePage
from .agent_log_page import AgentLogPage
from .artifact_page import ArtifactPage
from .configuration_page import ConfigurationPage
from .log_panel import LogPanel
from .pairing_page import PairingPage
from .task_page import TaskPage


class MainWindow(QMainWindow):
    def __init__(
        self,
        database: Database,
        logging_config: LoggingConfig,
        pairing_service: PairingService | None = None,
        control_plane_url: str = "wss://127.0.0.1:8443",
        certificate_fingerprint: str = "",
        on_shutdown_requested: Callable[[], None] | None = None,
        device_events: DeviceStateEvents | None = None,
        inventory_service: InventoryService | None = None,
        configuration_service: ConfigurationService | None = None,
        agent_log_service: AgentLogService | None = None,
        artifact_service: ArtifactService | None = None,
        task_service: TaskService | None = None,
        task_events: TaskStateEvents | None = None,
    ) -> None:
        super().__init__()
        self._on_shutdown_requested = on_shutdown_requested
        self._shutdown_requested = False
        self.setWindowTitle("AHRC 控制台（M1）")
        self.resize(1200, 720)
        tabs = QTabWidget()
        active_pairing_service = pairing_service or PairingService(database)
        active_device_events = device_events or active_pairing_service.device_events
        self.device_page = DevicePage(
            DeviceQueryService(database),
            active_pairing_service,
            inventory_service or InventoryService(database),
            active_device_events,
        )
        self.pairing_page = PairingPage(active_pairing_service, control_plane_url, certificate_fingerprint)
        self.configuration_page = ConfigurationPage(
            DeviceQueryService(database),
            configuration_service or ConfigurationService(database),
            active_device_events,
        )
        self.agent_log_page = AgentLogPage(
            DeviceQueryService(database),
            agent_log_service or AgentLogService(database),
            active_device_events,
        )
        active_artifact_service = artifact_service or ArtifactService(database, Path("data/artifacts"))
        self.artifact_page = ArtifactPage(active_artifact_service)
        active_task_service = task_service or TaskService(database, artifact_provider=active_artifact_service.provider())
        self.task_page = TaskPage(
            DeviceQueryService(database),
            active_task_service,
            active_device_events,
            task_events or active_task_service.events,
            active_artifact_service,
        )
        tabs.addTab(self.device_page, "设备")
        tabs.addTab(self.pairing_page, "配对")
        tabs.addTab(self.configuration_page, "配置")
        tabs.addTab(self.agent_log_page, "设备日志")
        tabs.addTab(self.artifact_page, "APK 制品")
        tabs.addTab(self.task_page, "任务")
        self.log_panel = LogPanel()
        self._ui_log_sink_id = add_ui_log_sink(logging_config, self.log_panel.write)
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(tabs)
        splitter.addWidget(self.log_panel)
        splitter.setSizes([480, 240])
        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(splitter)
        self.setCentralWidget(central)

    def closeEvent(self, event: QCloseEvent) -> None:
        """Let the async owner finish its cleanup before Qt exits its loop."""
        if self._on_shutdown_requested is None:
            super().closeEvent(event)
            return
        event.ignore()
        if self._shutdown_requested:
            return
        self._shutdown_requested = True
        self.hide()
        logger.remove(self._ui_log_sink_id)
        self._on_shutdown_requested()


async def run(
    database_path: Path,
    bind_host: str,
    port: int,
    advertise_host: str,
    certificate_dir: Path,
    logging_config: LoggingConfig,
) -> None:
    logger.info("starting desktop console: database={}, gateway={}:{}", database_path, bind_host, port)
    database = Database(database_path)
    await database.initialize()
    certificate = await CertificateStore(certificate_dir, advertise_host).ensure()
    provisioning_broker = ProvisioningBroker()
    device_events = DeviceStateEvents()
    pairing_service = PairingService(database, provisioning_broker, device_events)
    inventory_service = InventoryService(database)
    configuration_service = ConfigurationService(database)
    agent_log_service = AgentLogService(database)
    artifact_service = ArtifactService(database, database_path.parent / "artifacts")
    task_events = TaskStateEvents()
    artifact_provider = artifact_service.provider()
    task_service = TaskService(database, artifact_provider=artifact_provider, events=task_events)
    control_core = ControlCore(database, device_events, inventory_service, configuration_service, agent_log_service, task_service)
    await control_core.reconcile_after_gateway_restart()
    gateway_stop = asyncio.Event()
    gateway = WebSocketGateway(control_core, pairing_service, provisioning_broker, task_service, artifact_provider)
    inventory_service.set_collection_sender(gateway.request_inventory)
    configuration_service.set_sender(gateway.send_configuration)
    task_service.set_sender(gateway.dispatch_task)
    task_service.set_artifact_sender(gateway.deliver_artifact)
    gateway_task = asyncio.create_task(
        gateway.serve(
            bind_host, port, _build_tls_context(certificate.server_certificate_path, certificate.server_private_key_path), gateway_stop
        )
    )
    stopped = asyncio.Event()
    window = MainWindow(
        database,
        logging_config,
        pairing_service,
        control_plane_url=f"wss://{advertise_host}:{port}",
        certificate_fingerprint=certificate.server_fingerprint,
        on_shutdown_requested=stopped.set,
        device_events=device_events,
        inventory_service=inventory_service,
        configuration_service=configuration_service,
        agent_log_service=agent_log_service,
        artifact_service=artifact_service,
        task_service=task_service,
        task_events=task_events,
    )
    window.show()
    await window.device_page.refresh()
    await window.pairing_page.refresh_pending()
    await window.configuration_page.refresh()
    await window.agent_log_page.refresh()
    await window.artifact_page.refresh()
    await window.task_page.refresh()
    try:
        await stopped.wait()
    finally:
        logger.info("stopping desktop console")
        gateway_stop.set()
        await gateway_task
        await database.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="AHRC M1 desktop console")
    parser.add_argument("--database", type=Path, default=Path("data/ahrc.sqlite3"))
    parser.add_argument("--bind-host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--advertise-host", default="127.0.0.1", help="PC LAN address to include in the WSS URL and certificate SAN")
    parser.add_argument("--certificate-dir", type=Path, default=Path("data/certificates"))
    parser.add_argument("--config", type=Path, default=Path("data/ahrc.toml"), help="TOML file containing [logging] settings")
    args = parser.parse_args()
    try:
        logging_config = load_logging_config(args.config)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
        parser.error(f"could not load logging configuration {args.config}: {exc}")
    configure_logging(logging_config)
    logger.info("logging configured: ui_level={}, file_level={}, file={}", logging_config.ui_level, logging_config.file_level, logging_config.file_path)
    application = QApplication(sys.argv)
    # A normal last-window close would otherwise terminate qasync before the
    # coroutine above can close the embedded gateway and database.
    application.setQuitOnLastWindowClosed(False)
    loop = QEventLoop(application)
    asyncio.set_event_loop(loop)
    with loop:
        loop.run_until_complete(run(args.database, args.bind_host, args.port, args.advertise_host, args.certificate_dir, logging_config))


if __name__ == "__main__":
    main()
