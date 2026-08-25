"""Application logging configuration shared by the console and gateway."""

from __future__ import annotations

import logging
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from loguru import logger


DEFAULT_UI_LEVEL = "DEBUG"
DEFAULT_FILE_LEVEL = "DEBUG"
DEFAULT_FILE_PATH = Path("data/logs/ahrc.log")
LOG_FORMAT = "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level:<8} | {name}:{function}:{line} | {message}"


@dataclass(frozen=True, slots=True)
class LoggingConfig:
    ui_level: str = DEFAULT_UI_LEVEL
    file_level: str = DEFAULT_FILE_LEVEL
    file_path: Path = DEFAULT_FILE_PATH


def load_logging_config(path: Path) -> LoggingConfig:
    """Read logging settings from a TOML file, with DEBUG defaults when absent."""
    if not path.exists():
        return LoggingConfig()
    with path.open("rb") as handle:
        values = tomllib.load(handle)
    logging_values = values.get("logging", {})
    if not isinstance(logging_values, dict):
        raise ValueError("[logging] must be a TOML table")
    ui_level = _validate_level(logging_values.get("ui_level", DEFAULT_UI_LEVEL), "logging.ui_level")
    file_level = _validate_level(logging_values.get("file_level", DEFAULT_FILE_LEVEL), "logging.file_level")
    configured_path = logging_values.get("file_path", str(DEFAULT_FILE_PATH))
    if not isinstance(configured_path, str) or not configured_path.strip():
        raise ValueError("logging.file_path must be a non-empty string")
    return LoggingConfig(ui_level, file_level, Path(configured_path))


def configure_logging(config: LoggingConfig) -> None:
    """Configure Loguru file output and route standard-library loggers to it."""
    config.file_path.parent.mkdir(parents=True, exist_ok=True)
    logger.remove()
    logger.add(
        sys.stderr,
        level="DEBUG",
        format=LOG_FORMAT,
        colorize=False,
    )
    logger.add(
        str(config.file_path),
        level=config.file_level,
        format=LOG_FORMAT,
        encoding="utf-8",
        rotation="10 MB",
        retention="14 days",
        enqueue=True,
    )
    root = logging.getLogger()
    root.handlers[:] = [_LoguruInterceptHandler()]
    root.setLevel(logging.DEBUG)


def add_ui_log_sink(config: LoggingConfig, sink: Callable[[str], None]) -> int:
    """Attach a Qt-safe UI sink after the main window has been created."""
    return logger.add(sink, level=config.ui_level, format=LOG_FORMAT, colorize=False)


class _LoguruInterceptHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            level = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno
        logger.opt(depth=6, exception=record.exc_info).log(level, record.getMessage())


def _validate_level(value: object, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    normalized = value.upper()
    try:
        logger.level(normalized)
    except ValueError as exc:
        raise ValueError(f"{field_name} is not a valid Loguru level: {value}") from exc
    return normalized
