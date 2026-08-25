"""Desktop application entry point using one Qt + asyncio event loop."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from PySide6.QtWidgets import QApplication, QMainWindow, QTabWidget
from qasync import QEventLoop

from ..certificates import CertificateStore
from ..control import ControlCore
from ..database import Database
from ..gateway import WebSocketGateway, _build_tls_context
from ..pairing import PairingService
from ..provisioning import ProvisioningBroker
from ..services import DeviceQueryService
from .device_page import DevicePage
from .pairing_page import PairingPage


class MainWindow(QMainWindow):
    def __init__(self, database: Database, pairing_service: PairingService | None = None, control_plane_url: str = "wss://127.0.0.1:8443", certificate_fingerprint: str = "") -> None:
        super().__init__()
        self.setWindowTitle("AHRC 控制台（M1）")
        self.resize(1200, 720)
        tabs = QTabWidget()
        active_pairing_service = pairing_service or PairingService(database)
        self.device_page = DevicePage(DeviceQueryService(database), active_pairing_service)
        self.pairing_page = PairingPage(active_pairing_service, control_plane_url, certificate_fingerprint)
        tabs.addTab(self.device_page, "设备")
        tabs.addTab(self.pairing_page, "配对")
        self.setCentralWidget(tabs)


async def run(database_path: Path, bind_host: str, port: int, advertise_host: str, certificate_dir: Path) -> None:
    database = Database(database_path)
    await database.initialize()
    certificate = await CertificateStore(certificate_dir, advertise_host).ensure()
    provisioning_broker = ProvisioningBroker()
    pairing_service = PairingService(database, provisioning_broker)
    control_core = ControlCore(database)
    await control_core.reconcile_after_gateway_restart()
    gateway_stop = asyncio.Event()
    gateway_task = asyncio.create_task(
        WebSocketGateway(control_core, pairing_service, provisioning_broker).serve(
            bind_host, port, _build_tls_context(certificate.server_certificate_path, certificate.server_private_key_path), gateway_stop
        )
    )
    window = MainWindow(database, pairing_service, f"wss://{advertise_host}:{port}", certificate.server_fingerprint)
    window.show()
    await window.device_page.refresh()
    await window.pairing_page.refresh_pending()
    stopped = asyncio.Event()
    QApplication.instance().aboutToQuit.connect(stopped.set)
    try:
        await stopped.wait()
    finally:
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
    args = parser.parse_args()
    application = QApplication(sys.argv)
    loop = QEventLoop(application)
    asyncio.set_event_loop(loop)
    with loop:
        loop.run_until_complete(run(args.database, args.bind_host, args.port, args.advertise_host, args.certificate_dir))


if __name__ == "__main__":
    main()
