"""Optional WebSocket/TLS adapter around :class:`ahrc.control.ControlCore`."""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import logging
import ssl
import tomllib
from pathlib import Path
from typing import Any
from uuid import uuid4

from loguru import logger
from websockets.exceptions import ConnectionClosed

from .artifacts import ArtifactProvider, ArtifactService
from .certificates import CertificateStore
from .configuration import AgentConfiguration
from .control import ControlCore, Session
from .database import Database
from .device_events import DeviceStateEvents
from .errors import INTERNAL_ERROR, VALIDATION_FAILED, ProtocolError
from .inventory import parse_inventory_collect
from .logging_config import configure_logging, load_logging_config
from .pairing import PairingService
from .provisioning import ProvisioningBroker
from .protocol import Envelope, MAX_MESSAGE_BYTES, PROTOCOL_VERSION, utc_iso
from .task_events import TaskStateEvents
from .tasking import TaskExecution, TaskService

LOGGER = logging.getLogger(__name__)
ARTIFACT_TRANSFER_CHUNK_BYTES = 180 * 1024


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
    def __init__(
        self,
        core: ControlCore,
        pairing_service: PairingService,
        provisioning_broker: ProvisioningBroker,
        task_service: TaskService | None = None,
        artifact_provider: ArtifactProvider | None = None,
    ) -> None:
        self.core = core
        self.pairing_service = pairing_service
        self.provisioning_broker = provisioning_broker
        self._active_sessions: dict[str, tuple[Session, Any]] = {}
        self.task_service = task_service
        self.artifact_provider = artifact_provider

    async def handle_connection(self, websocket: Any) -> None:
        session: Session | None = None
        remote_address = self._remote_address(websocket)
        logger.info("network connection opened: remote_address={}", remote_address)
        try:
            async for raw in websocket:
                if isinstance(raw, bytes):
                    logger.warning("rejected binary control message: remote_address={}", remote_address)
                    await self._send_error(websocket, None, "VALIDATION_FAILED", "binary control messages are not supported")
                    continue
                try:
                    message = Envelope.from_json(raw)
                    logger.debug("network message received: type={}, device_id={}, request_id={}", message.type, message.device_id, message.request_id)
                    if session is None:
                        if message.type == "pairing.request":
                            response = await self._accept_pairing_request(message, websocket)
                        else:
                            session, response = await self.core.accept_hello(message, remote_address)
                            self._active_sessions[session.device_id] = (session, websocket)
                            if self.task_service is not None:
                                await self.task_service.dispatch_available()
                    else:
                        response = await self.core.receive(session, message)
                    if response is not None:
                        await websocket.send(response.to_json())
                        logger.debug("network response sent: type={}, device_id={}, request_id={}", response.type, response.device_id, response.request_id)
                except ProtocolError as exc:
                    logger.warning("protocol request rejected: code={}, remote_address={}, message={}", exc.code, remote_address, exc.message)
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
                active = self._active_sessions.get(session.device_id)
                if active is not None and active[0].session_id == session.session_id:
                    self._active_sessions.pop(session.device_id, None)
                await self.core.disconnect(session, "websocket_closed")
            logger.info("network connection closed: remote_address={}, device_id={}", remote_address, session.device_id if session else None)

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
        logger.info("pairing request accepted for operator review: pairing_id={}, remote_address={}", pairing_id, self._remote_address(websocket))
        from uuid import uuid4

        return Envelope(
            protocol_version=PROTOCOL_VERSION,
            message_id=str(uuid4()),
            type="pairing.pending",
            sent_at=utc_iso(),
            request_id=message.request_id,
            payload={"pairing_id": pairing_id, "status": "pending_approval"},
        )

    async def request_inventory(self, device_id: str, include_apps: bool = True) -> str | None:
        """Send a validated collection request to the device's current WSS session."""
        parse_inventory_collect({"include_apps": include_apps})
        active = self._active_sessions.get(device_id)
        if active is None:
            return None
        session, websocket = active
        from uuid import uuid4

        request_id = str(uuid4())
        message = Envelope(
            protocol_version=PROTOCOL_VERSION,
            message_id=str(uuid4()),
            type="inventory.collect",
            sent_at=utc_iso(),
            request_id=request_id,
            payload={"include_apps": include_apps},
            device_id=device_id,
        )
        try:
            await websocket.send(message.to_json())
        except ConnectionClosed:
            if self._active_sessions.get(device_id, (None, None))[0] == session:
                self._active_sessions.pop(device_id, None)
            return None
        logger.info("inventory collection requested: device_id={}, request_id={}, include_apps={}", device_id, request_id, include_apps)
        return request_id

    async def send_configuration(self, device_id: str, configuration: AgentConfiguration, request_id: str) -> bool:
        """Send a staged versioned configuration to an authenticated device."""
        active = self._active_sessions.get(device_id)
        if active is None:
            return False
        session, websocket = active
        message = Envelope(
            protocol_version=PROTOCOL_VERSION,
            message_id=str(uuid4()),
            type="config.apply",
            sent_at=utc_iso(),
            request_id=request_id,
            payload=configuration.as_payload(),
            device_id=device_id,
        )
        try:
            await websocket.send(message.to_json())
        except ConnectionClosed:
            if self._active_sessions.get(device_id, (None, None))[0] == session:
                self._active_sessions.pop(device_id, None)
            return False
        logger.info(
            "configuration sent: device_id={}, config_id={}, version={}, request_id={}",
            device_id,
            configuration.config_id,
            configuration.version,
            request_id,
        )
        return True

    async def dispatch_task(self, execution: TaskExecution) -> bool:
        """Deliver one scheduler-claimed execution to its authenticated device session."""
        active = self._active_sessions.get(execution.device_id)
        if active is None:
            return False
        session, websocket = active
        message = Envelope(
            protocol_version=PROTOCOL_VERSION,
            message_id=str(uuid4()),
            type="task.dispatch",
            sent_at=utc_iso(),
            request_id=execution.request_id,
            payload=execution.dispatch_payload(),
            device_id=execution.device_id,
        )
        try:
            await websocket.send(message.to_json())
        except ConnectionClosed:
            if self._active_sessions.get(execution.device_id, (None, None))[0] == session:
                self._active_sessions.pop(execution.device_id, None)
            return False
        logger.info(
            "task dispatched: task_id={}, execution_id={}, device_id={}, kind={}",
            execution.task_id,
            execution.execution_id,
            execution.device_id,
            execution.kind,
        )
        return True

    async def deliver_artifact(self, execution: TaskExecution) -> bool:
        """Stream one accepted install artifact in bounded JSON WSS messages.

        Artifact bytes never travel in the task-dispatch packet.  The Agent
        first durably accepts its task identity; only then do we send a start
        manifest, sequential Base64 chunks, and a completion marker.  Each
        individual envelope is checked against the protocol's 256 KiB limit.
        """
        if execution.kind != "app.install" or self.artifact_provider is None:
            return False
        active = self._active_sessions.get(execution.device_id)
        if active is None:
            return False
        session, websocket = active
        parameters = execution.parameters
        artifact_id = parameters.get("artifact_id")
        if not isinstance(artifact_id, str):
            logger.error("install execution has no artifact id: execution_id={}", execution.execution_id)
            return False
        artifact = await self.artifact_provider.get(artifact_id)
        if artifact is None or not self._artifact_matches_execution(artifact, parameters):
            logger.error("install artifact no longer matches task: execution_id={}, artifact_id={}", execution.execution_id, artifact_id)
            return False
        total_chunks = (artifact.size_bytes + ARTIFACT_TRANSFER_CHUNK_BYTES - 1) // ARTIFACT_TRANSFER_CHUNK_BYTES

        async def send_transfer(message_type: str, payload: dict[str, Any]) -> bool:
            message = Envelope(
                protocol_version=PROTOCOL_VERSION,
                message_id=str(uuid4()),
                type=message_type,
                sent_at=utc_iso(),
                request_id=execution.request_id,
                payload=payload,
                device_id=execution.device_id,
            )
            encoded = message.to_json()
            if len(encoded.encode("utf-8")) > MAX_MESSAGE_BYTES:
                logger.error(
                    "artifact transfer envelope exceeds limit: type={}, execution_id={}, bytes={}",
                    message_type, execution.execution_id, len(encoded.encode("utf-8")),
                )
                return False
            try:
                await websocket.send(encoded)
                return True
            except ConnectionClosed:
                if self._active_sessions.get(execution.device_id, (None, None))[0] == session:
                    self._active_sessions.pop(execution.device_id, None)
                return False

        start = {
            "task_id": execution.task_id,
            "execution_id": execution.execution_id,
            **parameters,
            "chunk_size": ARTIFACT_TRANSFER_CHUNK_BYTES,
            "total_chunks": total_chunks,
        }
        if not await send_transfer("artifact.transfer.start", start):
            return False
        digest = hashlib.sha256()
        sent_bytes = 0
        sequence = 0
        try:
            async for chunk in self.artifact_provider.iter_chunks(artifact_id, ARTIFACT_TRANSFER_CHUNK_BYTES):
                if not chunk or len(chunk) > ARTIFACT_TRANSFER_CHUNK_BYTES:
                    logger.error("artifact provider yielded invalid chunk: execution_id={}", execution.execution_id)
                    return False
                digest.update(chunk)
                sent_bytes += len(chunk)
                payload = {
                    "task_id": execution.task_id,
                    "execution_id": execution.execution_id,
                    "artifact_id": artifact_id,
                    "sha256": artifact.sha256,
                    "sequence": sequence,
                    "total_chunks": total_chunks,
                    "data_base64": base64.b64encode(chunk).decode("ascii"),
                }
                if not await send_transfer("artifact.transfer.chunk", payload):
                    return False
                sequence += 1
        except Exception:
            logger.exception("could not read artifact for delivery: execution_id={}", execution.execution_id)
            return False
        if sequence != total_chunks or sent_bytes != artifact.size_bytes or digest.hexdigest() != artifact.sha256:
            logger.error("artifact source integrity check failed during delivery: execution_id={}", execution.execution_id)
            return False
        complete = {
            "task_id": execution.task_id,
            "execution_id": execution.execution_id,
            "artifact_id": artifact_id,
            "sha256": artifact.sha256,
            "size_bytes": artifact.size_bytes,
            "total_chunks": total_chunks,
        }
        if not await send_transfer("artifact.transfer.complete", complete):
            return False
        logger.info(
            "APK artifact delivered: task_id={}, execution_id={}, device_id={}, artifact_id={}, chunks={}",
            execution.task_id, execution.execution_id, execution.device_id, artifact_id, total_chunks,
        )
        return True

    @staticmethod
    def _artifact_matches_execution(artifact: Any, parameters: dict[str, Any]) -> bool:
        metadata = artifact.metadata
        return (
            artifact.artifact_type == "apk"
            and artifact.status == "ready"
            and artifact.artifact_id == parameters.get("artifact_id")
            and artifact.sha256 == parameters.get("sha256")
            and artifact.size_bytes == parameters.get("size_bytes")
            and metadata.package_name == parameters.get("package_name")
            and metadata.version_name == parameters.get("version_name")
            and metadata.version_code == parameters.get("version_code")
            and metadata.certificate_sha256 == parameters.get("certificate_sha256")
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
            logger.debug("network error response sent: code={}, request_id={}", code, error.request_id)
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
    device_events = DeviceStateEvents()
    pairing_service = PairingService(database, broker, device_events)
    artifact_service = ArtifactService(database, args.database.parent / "artifacts")
    artifact_provider = artifact_service.provider()
    task_service = TaskService(database, artifact_provider=artifact_provider, events=TaskStateEvents())
    control_core = ControlCore(database, device_events, task_service=task_service)
    await control_core.reconcile_after_gateway_restart()
    try:
        gateway = WebSocketGateway(control_core, pairing_service, broker, task_service, artifact_provider)
        task_service.set_sender(gateway.dispatch_task)
        task_service.set_artifact_sender(gateway.deliver_artifact)
        await gateway.serve(args.host, args.port, _build_tls_context(certificate.server_certificate_path, certificate.server_private_key_path))
    finally:
        await database.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="AHRC M1 local WSS agent gateway")
    parser.add_argument("--database", type=Path, default=Path("data/ahrc.sqlite3"))
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--certificate-dir", type=Path, default=Path("data/certificates"))
    parser.add_argument("--advertise-host", default="127.0.0.1", help="LAN address placed in the server certificate SAN")
    parser.add_argument("--config", type=Path, default=Path("data/ahrc.toml"), help="TOML file containing [logging] settings")
    args = parser.parse_args()
    try:
        logging_config = load_logging_config(args.config)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
        parser.error(f"could not load logging configuration {args.config}: {exc}")
    configure_logging(logging_config)
    logger.info("starting gateway: host={}, port={}, database={}", args.host, args.port, args.database)
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
