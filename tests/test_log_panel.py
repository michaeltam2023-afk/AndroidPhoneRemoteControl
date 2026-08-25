from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from ahrc.gui.log_panel import LogPanel


class LogPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def test_level_filters_hide_and_restore_received_lines(self) -> None:
        panel = LogPanel()
        panel.write("2026-01-01 00:00:00.000 | DEBUG    | test | debug message")
        panel.write("2026-01-01 00:00:00.000 | INFO     | test | info message")
        self.application.processEvents()

        panel.level_filters["DEBUG"].setChecked(False)

        self.assertNotIn("debug message", panel.output.toPlainText())
        self.assertIn("info message", panel.output.toPlainText())
        panel.level_filters["DEBUG"].setChecked(True)
        self.assertIn("debug message", panel.output.toPlainText())

    def test_clear_removes_buffered_lines(self) -> None:
        panel = LogPanel()
        panel.write("2026-01-01 00:00:00.000 | ERROR    | test | error message")
        self.application.processEvents()

        panel.clear()
        panel.level_filters["ERROR"].setChecked(False)
        panel.level_filters["ERROR"].setChecked(True)

        self.assertEqual("", panel.output.toPlainText())

    def test_keeps_at_most_300_received_lines(self) -> None:
        panel = LogPanel()
        for number in range(301):
            panel.write(f"2026-01-01 00:00:00.000 | INFO     | test | line {number}")
        self.application.processEvents()

        self.assertNotIn("line 0", panel.output.toPlainText())
        self.assertIn("line 300", panel.output.toPlainText())
        self.assertLessEqual(panel.output.document().blockCount(), 300)
