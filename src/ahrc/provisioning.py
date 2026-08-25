"""In-memory, one-time credential delivery over the pinned pairing WSS session."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import uuid4

from loguru import logger

from .pairing import ProvisionedDevice
from .protocol import Envelope, PROTOCOL_VERSION, utc_iso

Sender = Callable[[str], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class PendingDelivery:
    connection_id: int
    sender: Sender
    request_id: str


class ProvisioningBroker:
    """Does not persist credentials: delivery is only possible to a live pairing socket."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._deliveries: dict[str, PendingDelivery] = {}

    async def bind(self, pairing_id: str, connection: object, sender: Sender, request_id: str) -> None:
        async with self._lock:
            self._deliveries[pairing_id] = PendingDelivery(id(connection), sender, request_id)
        logger.debug("pairing delivery channel bound: pairing_id={}", pairing_id)

    async def unbind(self, connection: object) -> None:
        connection_id = id(connection)
        async with self._lock:
            for pairing_id, delivery in tuple(self._deliveries.items()):
                if delivery.connection_id == connection_id:
                    del self._deliveries[pairing_id]
                    logger.debug("pairing delivery channel unbound: pairing_id={}", pairing_id)

    async def deliver(self, pairing_id: str, provisioned: ProvisionedDevice) -> bool:
        async with self._lock:
            pending = self._deliveries.pop(pairing_id, None)
        if pending is None:
            logger.warning("pairing credential delivery requested without an active channel: pairing_id={}", pairing_id)
            return False
        message = Envelope(
            protocol_version=PROTOCOL_VERSION,
            message_id=str(uuid4()),
            type="pairing.approved",
            sent_at=utc_iso(),
            request_id=pending.request_id,
            payload={"device_id": provisioned.device_id, "device_credential": provisioned.device_credential},
        )
        try:
            await pending.sender(message.to_json())
        except Exception:
            logger.exception("pairing credential delivery failed: pairing_id={}", pairing_id)
            return False
        logger.info("pairing credential delivered: pairing_id={}, device_id={}", pairing_id, provisioned.device_id)
        return True
