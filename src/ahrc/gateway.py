"""Optional WebSocket/TLS adapter around :class:`ahrc.control.ControlCore`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import ssl
from pathlib import Path
from typing import Any

from .control import ControlCore, Session
from .database import Database
from .errors import INTERNAL_ERROR, ProtocolError
from .protocol import Envelope, MAX_MESSAGE_BYTES, PROTOCOL_VERSION, utc_iso

LOGGER = logging.getLogger(__name__)


class WebSocketGateway:
    def __init__(self, core: ControlCore) -> None:
        self.core = core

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
                        session, response = await self.core.accept_hello(message, remote_address)
                    else:
                        response = await self.core.receive(session, message)
                    if response is not None:
                        await websocket.send(response.to_json())
                except ProtocolError as exc:
                    await self._send_error(websocket, None, exc.code, exc.message)
        except Exception:
            LOGGER.exception("unhandled gateway connection error")
            await self._send_error(websocket, None, INTERNAL_ERROR, "internal gateway error")
        finally:
            if session is not None:
                await self.core.disconnect(session, "websocket_closed")

    async def serve(self, host: str, port: int, tls_context: ssl.SSLContext) -> None:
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
        ):
            LOGGER.info("WSS gateway listening on %s:%d", host, port)
            await asyncio.Future()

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
    try:
        await WebSocketGateway(ControlCore(database)).serve(args.host, args.port, _build_tls_context(args.cert, args.key))
    finally:
        await database.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="AHRC M1 local WSS agent gateway")
    parser.add_argument("--database", type=Path, default=Path("data/ahrc.sqlite3"))
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--cert", type=Path, required=True)
    parser.add_argument("--key", type=Path, required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
