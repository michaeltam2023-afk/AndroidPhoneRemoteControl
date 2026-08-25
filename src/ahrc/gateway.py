"""Optional WebSocket/TLS adapter around :class:`ahrc.control.ControlCore`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import ssl
from pathlib import Path
from typing import Any

from websockets.exceptions import ConnectionClosed

from .certificates import CertificateStore
from .control import ControlCore, Session
from .database import Database
from .errors import INTERNAL_ERROR, VALIDATION_FAILED, ProtocolError
from .pairing import PairingService
from .provisioning import ProvisioningBroker
from .protocol import Envelope, MAX_MESSAGE_BYTES, PROTOCOL_VERSION, utc_iso

LOGGER = logging.getLogger(__name__)


class _AbortedHandshakeFilter(logging.Filter):
    """Ignore a peer closing its TCP socket before sending any HTTP bytes.

    This is a normal outcome when Android cancels a WebSocket while changing
    networks.  It isn't a protocol error and the gateway has no session to
    clean up yet, so emitting a traceback only obscures real failures.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.getMessage() != "opening handshake failed" or not record.exc_info:
            return True
        error = record.exc_info[1]
        while error is not None:
            if isinstance(error, EOFError) and str(error) == "connection closed while reading HTTP request line":
                return False
            error = error.__cause__
        return True


class WebSocketGateway:
    def __init__(self, core: ControlCore, pairing_service: PairingService, provisioning_broker: ProvisioningBroker) -> None:
        self.core = core
        self.pairing_service = pairing_service
        self.provisioning_broker = provisioning_broker

    async def handle_connection(self, websocket: Any) -> None:
        session: Session | None = None
        remote_address = self._remote_address(websocket)
        try:
            async for raw in websocket:
                if isinstance(raw, bytes):
                    await self._send_error(websocket, None, "VALIDATION_FAILED", "binary control messages are not supported")
                    continue
                try:
                    message = Envelope.from_json(raw)
                    if session is None:
                        if message.type == "pairing.request":
                            response = await self._accept_pairing_request(message, websocket)
                        else:
                            session, response = await self.core.accept_hello(message, remote_address)
                    else:
                        response = await self.core.receive(session, message)
                    if response is not None:
                        await websocket.send(response.to_json())
                except ProtocolError as exc:
                    await self._send_error(websocket, None, exc.code, exc.message)
                    if session is not None and exc.code == "AUTH_FAILED":
                        await websocket.close(code=1008, reason="authentication failed")
                        break
        except ConnectionClosed as exc:
            # Android cancels the previous socket during network changes and
            # profile replacement. A close frame isn't guaranteed in that
            # case, but the session cleanup below is still sufficient.
            LOGGER.debug("gateway connection closed: %s", exc)
        except Exception:
            LOGGER.exception("unhandled gateway connection error")
            await self._send_error(websocket, None, INTERNAL_ERROR, "internal gateway error")
        finally:
            await self.provisioning_broker.unbind(websocket)
            if session is not None:
                await self.core.disconnect(session, "websocket_closed")

    async def _accept_pairing_request(self, message: Envelope, websocket: Any) -> Envelope:
        payload = message.payload
        pairing_id = payload.get("pairing_id")
        secret = payload.get("pairing_secret")
        public_key = payload.get("public_key")
        hardware_summary = payload.get("hardware_summary")
        capabilities = payload.get("capabilities")
        if not isinstance(pairing_id, str) or not isinstance(secret, str) or not isinstance(public_key, str):
            raise ProtocolError(VALIDATION_FAILED, "pairing_id, pairing_secret and public_key are required")
        if not isinstance(hardware_summary, dict) or not isinstance(capabilities, list):
            raise ProtocolError(VALIDATION_FAILED, "hardware_summary object and capabilities list are required")
        await self.pairing_service.submit_request(pairing_id, secret, public_key, hardware_summary, capabilities)
        await self.provisioning_broker.bind(pairing_id, websocket, websocket.send, message.request_id)
        from uuid import uuid4

        return Envelope(
            protocol_version=PROTOCOL_VERSION,
            message_id=str(uuid4()),
            type="pairing.pending",
            sent_at=utc_iso(),
            request_id=message.request_id,
            payload={"pairing_id": pairing_id, "status": "pending_approval"},
        )

    async def serve(self, host: str, port: int, tls_context: ssl.SSLContext, stop_event: asyncio.Event | None = None) -> None:
        try:
            from websockets.asyncio.server import serve
        except ImportError as exc:  # pragma: no cover - deployment dependency guard
            raise RuntimeError("install project dependencies before starting the WSS gateway") from exc
        async with serve(
            self.handle_connection,
            host,
            port,
            ssl=tls_context,
            max_size=MAX_MESSAGE_BYTES,
            compression=None,
            # Network callbacks normally close Android sockets immediately.
            # These pings bound detection of half-open Wi-Fi connections.
            ping_interval=5,
            ping_timeout=5,
            logger=self._websocket_logger(),
        ):
            LOGGER.info("WSS gateway listening on %s:%d", host, port)
            if stop_event is None:
                await asyncio.Future()
            else:
                await stop_event.wait()

    @staticmethod
    def _websocket_logger() -> logging.Logger:
        logger = LOGGER.getChild("websockets")
        if not any(isinstance(item, _AbortedHandshakeFilter) for item in logger.filters):
            logger.addFilter(_AbortedHandshakeFilter())
        return logger

    async def _send_error(self, websocket: Any, request_id: str | None, code: str, message: str) -> None:
        from uuid import uuid4

        error = Envelope(
            protocol_version=PROTOCOL_VERSION,
            message_id=str(uuid4()),
            type="error",
            sent_at=utc_iso(),
            request_id=request_id or str(uuid4()),
            payload={"code": code, "message": message},
        )
        try:
            await websocket.send(error.to_json())
        except Exception:
            LOGGER.debug("could not send protocol error", exc_info=True)

    @staticmethod
    def _remote_address(websocket: Any) -> str | None:
        address = getattr(websocket, "remote_address", None)
        if isinstance(address, tuple) and address:
            return str(address[0])
        return str(address) if address else None


def _build_tls_context(cert_path: Path, key_path: Path) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(certfile=cert_path, keyfile=key_path)
    return context


async def _run(args: argparse.Namespace) -> None:
    database = Database(args.database)
    await database.initialize()
    certificate = await CertificateStore(args.certificate_dir, args.advertise_host).ensure()
    broker = ProvisioningBroker()
    pairing_service = PairingService(database, broker)
    control_core = ControlCore(database)
    await control_core.reconcile_after_gateway_restart()
    try:
        await WebSocketGateway(control_core, pairing_service, broker).serve(args.host, args.port, _build_tls_context(certificate.server_certificate_path, certificate.server_private_key_path))
    finally:
        await database.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="AHRC M1 local WSS agent gateway")
    parser.add_argument("--database", type=Path, default=Path("data/ahrc.sqlite3"))
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--certificate-dir", type=Path, default=Path("data/certificates"))
    parser.add_argument("--advertise-host", default="127.0.0.1", help="LAN address placed in the server certificate SAN")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
