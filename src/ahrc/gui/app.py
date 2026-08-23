"""Desktop application entry point using one Qt + asyncio event loop."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from PySide6.QtWidgets import QApplication, QMainWindow, QTabWidget
from qasync import QEventLoop

from ..database import Database
from ..pairing import PairingService
from ..services import DeviceQueryService
from .device_page import DevicePage
from .pairing_page import PairingPage


class MainWindow(QMainWindow):
    def __init__(self, database: Database) -> None:
        super().__init__()
        self.setWindowTitle("AHRC 控制台（M1）")
        self.resize(1200, 720)
        tabs = QTabWidget()
        self.device_page = DevicePage(DeviceQueryService(database))
        self.pairing_page = PairingPage(PairingService(database))
        tabs.addTab(self.device_page, "设备")
        tabs.addTab(self.pairing_page, "配对")
        self.setCentralWidget(tabs)


async def run(database_path: Path) -> None:
    database = Database(database_path)
    await database.initialize()
    window = MainWindow(database)
    window.show()
    await window.device_page.refresh()
    await window.pairing_page.refresh_pending()
    stopped = asyncio.Event()
    QApplication.instance().aboutToQuit.connect(stopped.set)
    try:
        await stopped.wait()
    finally:
        await database.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="AHRC M1 desktop console")
    parser.add_argument("--database", type=Path, default=Path("data/ahrc.sqlite3"))
    args = parser.parse_args()
    application = QApplication(sys.argv)
    loop = QEventLoop(application)
    asyncio.set_event_loop(loop)
    with loop:
        loop.run_until_complete(run(args.database))


if __name__ == "__main__":
    main()
