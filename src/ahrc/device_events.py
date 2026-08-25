"""In-process notifications for persisted device-state changes.

The control core is the single writer for connected-session state, while the
pairing service owns provisioning and revocation state.  Publishing through
this small boundary lets presentation code react to those writes instead of
polling the database.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from loguru import logger


@dataclass(frozen=True, slots=True)
class DeviceStateChanged:
    """A device row has been persisted with new state-visible values."""

    device_id: str
    previous_status: str | None
    status: str
    last_online_at: str | None
    reason: str


DeviceStateListener = Callable[[DeviceStateChanged], None]


class DeviceStateEvents:
    """Synchronous, in-process fan-out for device state changes.

    State is committed before an event is emitted.  A faulty observer must
    never turn a successful device operation into a failed one.
    """

    def __init__(self) -> None:
        self._listeners: set[DeviceStateListener] = set()

    def subscribe(self, listener: DeviceStateListener) -> Callable[[], None]:
        self._listeners.add(listener)

        def unsubscribe() -> None:
            self._listeners.discard(listener)

        return unsubscribe

    def publish(self, event: DeviceStateChanged) -> None:
        logger.debug(
            "device state changed: device_id={}, previous_status={}, status={}, reason={}",
            event.device_id,
            event.previous_status,
            event.status,
            event.reason,
        )
        for listener in tuple(self._listeners):
            try:
                listener(event)
            except Exception:
                logger.exception("device state listener failed: device_id={}", event.device_id)
