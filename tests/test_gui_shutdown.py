from __future__ import annotations

import asyncio
import os
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
from qasync import QEventLoop

from ahrc.database import Database
from ahrc.gui.app import MainWindow
from ahrc.logging_config import LoggingConfig


class DesktopShutdownTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def test_window_close_completes_the_async_shutdown_waiter(self) -> None:
        self.application.setQuitOnLastWindowClosed(False)
        loop = QEventLoop(self.application)
        asyncio.set_event_loop(loop)

        async def close_window() -> None:
            stopped = asyncio.Event()
            window = MainWindow(
                Database(Path("test.sqlite3")),
                LoggingConfig(),
                on_shutdown_requested=stopped.set,
            )
            window.show()
            loop.call_soon(window.close)
            await stopped.wait()

        with loop:
            loop.run_until_complete(close_window())

