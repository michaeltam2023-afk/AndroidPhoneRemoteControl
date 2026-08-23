"""Stable M1 error codes and protocol-facing exceptions."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ProtocolError(Exception):
    code: str
    message: str

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


AUTH_FAILED = "AUTH_FAILED"
PROTOCOL_UNSUPPORTED = "PROTOCOL_UNSUPPORTED"
VALIDATION_FAILED = "VALIDATION_FAILED"
DEVICE_OFFLINE = "DEVICE_OFFLINE"
INTERNAL_ERROR = "INTERNAL_ERROR"
