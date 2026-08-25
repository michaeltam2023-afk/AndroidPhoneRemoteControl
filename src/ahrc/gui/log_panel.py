"""Bounded, thread-safe Loguru output panel for the desktop application."""

from __future__ import annotations

from collections import deque

from PySide6.QtCore import Signal
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QCheckBox, QHBoxLayout, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget


class LogPanel(QWidget):
    """Displays and filters the latest 300 log lines without affecting file output."""

    _line_received = Signal(str)
    _LEVEL_GROUPS = {
        "DEBUG": {"TRACE", "DEBUG"},
        "INFO": {"INFO", "SUCCESS"},
        "WARNING": {"WARNING"},
        "ERROR": {"ERROR", "CRITICAL"},
    }

    def __init__(self) -> None:
        super().__init__()
        self._lines: deque[str] = deque(maxlen=300)
        self.output = QPlainTextEdit(readOnly=True)
        self.output.document().setMaximumBlockCount(300)
        self.level_filters = {
            level: QCheckBox(label, checked=True)
            for level, label in (("DEBUG", "Debug"), ("INFO", "Info"), ("WARNING", "Warning"), ("ERROR", "Error"))
        }
        self.clear_button = QPushButton("清空日志")
        controls = QHBoxLayout()
        for checkbox in self.level_filters.values():
            controls.addWidget(checkbox)
            checkbox.toggled.connect(lambda _: self._render())
        controls.addStretch()
        controls.addWidget(self.clear_button)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.addLayout(controls)
        layout.addWidget(self.output)
        self.clear_button.clicked.connect(self.clear)
        self._line_received.connect(self._receive_line)

    def write(self, message: str) -> None:
        """Loguru sink. A signal keeps UI updates on the Qt main thread."""
        self._line_received.emit(message.rstrip())

    def clear(self) -> None:
        self._lines.clear()
        self.output.clear()

    def _receive_line(self, line: str) -> None:
        self._lines.append(line)
        self._render()

    def _render(self) -> None:
        visible_lines = (line for line in self._lines if self._is_visible(line))
        self.output.setPlainText("\n".join(visible_lines))
        cursor = self.output.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        self.output.setTextCursor(cursor)

    def _is_visible(self, line: str) -> bool:
        level = self._level_for_line(line)
        return self.level_filters[level].isChecked() if level is not None else True

    @classmethod
    def _level_for_line(cls, line: str) -> str | None:
        parts = line.split("|", maxsplit=2)
        if len(parts) < 2:
            return None
        source_level = parts[1].strip().upper()
        return next((level for level, values in cls._LEVEL_GROUPS.items() if source_level in values), None)
