"""P3-A controlled local APK artifact store and metadata extraction."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import subprocess
import tempfile
import zipfile
from collections.abc import AsyncIterator, Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from .database import Database
from .protocol import utc_iso


SHA256_RE = re.compile(r"[0-9a-f]{64}")
PACKAGE_RE = re.compile(r"^package:\s+name='([^']+)'\s+versionCode='([^']*)'\s+versionName='([^']*)'", re.MULTILINE)
LABEL_RE = re.compile(r"^application-label:'([^']*)'", re.MULTILINE)
CERTIFICATE_RE = re.compile(r"^Signer #1 certificate SHA-256 digest:\s*([0-9A-Fa-f]{64})\s*$", re.MULTILINE)
CommandRunner = Callable[[list[str]], str]


class ArtifactError(ValueError):
    """A safe, user-displayable reason why an artifact cannot be imported."""


@dataclass(frozen=True, slots=True)
class ApkMetadata:
    package_name: str
    version_name: str
    version_code: int
    certificate_sha256: str
    application_label: str | None


@dataclass(frozen=True, slots=True)
class ArtifactRecord:
    artifact_id: str
    artifact_type: str
    sha256: str
    size_bytes: int
    relative_path: str
    metadata: ApkMetadata
    status: str
    created_at: str


@dataclass(frozen=True, slots=True)
class _StagedArtifact:
    temporary_path: Path
    sha256: str
    size_bytes: int


class ArtifactProvider(Protocol):
    """Location-independent source for future WSS/object-storage transfers."""

    async def get(self, artifact_id: str) -> ArtifactRecord | None: ...

    async def iter_chunks(self, artifact_id: str, chunk_size: int = 256 * 1024) -> AsyncIterator[bytes]: ...


class LocalArtifactProvider:
    """Read-only provider backed by :class:`ArtifactService`'s controlled root."""

    def __init__(self, artifacts: "ArtifactService") -> None:
        self.artifacts = artifacts

    async def get(self, artifact_id: str) -> ArtifactRecord | None:
        return await self.artifacts.get(artifact_id)

    async def iter_chunks(self, artifact_id: str, chunk_size: int = 256 * 1024) -> AsyncIterator[bytes]:
        if not 1 <= chunk_size <= 256 * 1024:
            raise ValueError("chunk_size must be between 1 and 256 KiB")
        record = await self.artifacts.get(artifact_id)
        if record is None:
            raise ArtifactError("制品不存在")
        path = self.artifacts.content_path(record)
        if not path.is_file():
            raise ArtifactError("制品内容文件缺失")
        with path.open("rb") as source:
            while chunk := await asyncio.to_thread(source.read, chunk_size):
                yield chunk


class ArtifactService:
    """Imports APKs into a content-addressed directory outside the UI thread."""

    def __init__(self, database: Database, storage_root: Path, command_runner: CommandRunner | None = None) -> None:
        self.database = database
        self.storage_root = storage_root.resolve()
        self._command_runner = command_runner or _run_command

    async def import_apk(self, source_path: Path) -> ArtifactRecord:
        """Copy, hash, parse, and atomically publish an APK selected by the operator."""
        staged = await asyncio.to_thread(self._stage_source, source_path)
        try:
            existing = await self._get_by_hash(staged.sha256)
            if existing is not None:
                existing_path = self.content_path(existing)
                if not existing_path.is_file():
                    await asyncio.to_thread(self._publish_staged, staged.temporary_path, existing_path)
                    if not existing_path.is_file():
                        raise ArtifactError("无法恢复缺失的制品内容文件")
                await self._audit_import(existing)
                return existing
            metadata = await asyncio.to_thread(self._parse_apk, staged.temporary_path)
            final_path = self._content_path_for_hash(staged.sha256)
            created_content = await asyncio.to_thread(self._publish_staged, staged.temporary_path, final_path)
            try:
                record = await self.database.transaction(
                    lambda connection: self._insert_or_get(connection, staged, metadata, final_path)
                )
            except Exception:
                if created_content:
                    await asyncio.to_thread(_safe_unlink, final_path)
                raise
            await self._audit_import(record)
            return record
        finally:
            await asyncio.to_thread(_safe_unlink, staged.temporary_path)

    async def list_artifacts(self, artifact_type: str | None = None) -> list[ArtifactRecord]:
        where = ""
        parameters: tuple[object, ...] = ()
        if artifact_type is not None:
            where = "WHERE artifact_type=?"
            parameters = (artifact_type,)
        rows = await self.database.fetchall(
            f"""SELECT artifact_id, artifact_type, sha256, size_bytes, relative_path, metadata_json, status, created_at
                  FROM artifacts {where} ORDER BY created_at DESC, rowid DESC""",
            parameters,
        )
        return [self._record_from_row(row) for row in rows]

    async def get(self, artifact_id: str) -> ArtifactRecord | None:
        row = await self.database.fetchone(
            """SELECT artifact_id, artifact_type, sha256, size_bytes, relative_path, metadata_json, status, created_at
               FROM artifacts WHERE artifact_id=?""",
            (artifact_id,),
        )
        return self._record_from_row(row) if row is not None else None

    def content_path(self, record: ArtifactRecord) -> Path:
        candidate = (self.storage_root / record.relative_path).resolve()
        root = self.storage_root.resolve()
        if candidate.parent != root and root not in candidate.parents:
            raise ArtifactError("制品路径不在受控存储目录中")
        return candidate

    def provider(self) -> LocalArtifactProvider:
        return LocalArtifactProvider(self)

    def _stage_source(self, source_path: Path) -> _StagedArtifact:
        try:
            source = source_path.expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ArtifactError("所选 APK 文件不存在或无法访问") from exc
        if not source.is_file():
            raise ArtifactError("所选路径不是文件")
        self.storage_root.mkdir(parents=True, exist_ok=True)
        temporary_dir = self.storage_root / ".tmp"
        temporary_dir.mkdir(mode=0o700, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix="apk-", suffix=".tmp", dir=temporary_dir)
        digest = hashlib.sha256()
        size_bytes = 0
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as destination, source.open("rb") as input_file:
                while chunk := input_file.read(1024 * 1024):
                    digest.update(chunk)
                    size_bytes += len(chunk)
                    destination.write(chunk)
            if size_bytes == 0:
                raise ArtifactError("APK 文件为空")
            self._verify_apk_archive(temporary_path)
            return _StagedArtifact(temporary_path, digest.hexdigest(), size_bytes)
        except Exception:
            _safe_unlink(temporary_path)
            raise

    @staticmethod
    def _verify_apk_archive(path: Path) -> None:
        try:
            with zipfile.ZipFile(path) as archive:
                if "AndroidManifest.xml" not in archive.namelist():
                    raise ArtifactError("所选文件不是有效 APK：缺少 AndroidManifest.xml")
        except zipfile.BadZipFile as exc:
            raise ArtifactError("所选文件不是有效 APK 压缩包") from exc

    def _parse_apk(self, path: Path) -> ApkMetadata:
        aapt, apksigner = _find_android_build_tools()
        try:
            badging = self._command_runner([str(aapt), "dump", "badging", str(path)])
            signer_output = self._command_runner([str(apksigner), "verify", "--print-certs", str(path)])
        except ArtifactError:
            raise
        except OSError as exc:
            raise ArtifactError("无法启动 Android SDK 的 APK 解析工具") from exc
        package_match = PACKAGE_RE.search(badging)
        if package_match is None:
            raise ArtifactError("无法从 APK 解析包名和版本信息")
        package_name, version_code, version_name = package_match.groups()
        if not package_name or not version_name or not version_code.isdecimal():
            raise ArtifactError("APK 包名或版本信息无效")
        certificate_match = CERTIFICATE_RE.search(signer_output)
        if certificate_match is None:
            raise ArtifactError("无法验证 APK 签名证书；请确认 APK 已签名")
        return ApkMetadata(
            package_name=package_name,
            version_name=version_name,
            version_code=int(version_code),
            certificate_sha256=certificate_match.group(1).lower(),
            application_label=(LABEL_RE.search(badging).group(1) if LABEL_RE.search(badging) else None),
        )

    def _publish_staged(self, temporary_path: Path, final_path: Path) -> bool:
        final_path.parent.mkdir(parents=True, exist_ok=True)
        if final_path.exists():
            return False
        os.replace(temporary_path, final_path)
        return True

    def _insert_or_get(
        self, connection, staged: _StagedArtifact, metadata: ApkMetadata, final_path: Path
    ) -> ArtifactRecord:
        existing = connection.execute(
            """SELECT artifact_id, artifact_type, sha256, size_bytes, relative_path, metadata_json, status, created_at
               FROM artifacts WHERE sha256=?""",
            (staged.sha256,),
        ).fetchone()
        if existing is not None:
            return self._record_from_row(dict(existing))
        artifact_id = str(uuid4())
        now = utc_iso()
        relative_path = str(final_path.relative_to(self.storage_root)).replace("\\", "/")
        connection.execute(
            """INSERT INTO artifacts
               (artifact_id, organization_id, artifact_type, sha256, size_bytes, relative_path, metadata_json,
                status, retention_until, created_at, updated_at)
               VALUES (?, NULL, 'apk', ?, ?, ?, ?, 'ready', NULL, ?, ?)""",
            (
                artifact_id,
                staged.sha256,
                staged.size_bytes,
                relative_path,
                json.dumps(asdict(metadata), ensure_ascii=False, separators=(",", ":"), sort_keys=True),
                now,
                now,
            ),
        )
        return ArtifactRecord(artifact_id, "apk", staged.sha256, staged.size_bytes, relative_path, metadata, "ready", now)

    async def _get_by_hash(self, sha256: str) -> ArtifactRecord | None:
        row = await self.database.fetchone(
            """SELECT artifact_id, artifact_type, sha256, size_bytes, relative_path, metadata_json, status, created_at
               FROM artifacts WHERE sha256=?""",
            (sha256,),
        )
        return self._record_from_row(row) if row is not None else None

    async def _audit_import(self, record: ArtifactRecord) -> None:
        await self.database.execute(
            """INSERT INTO audit_events (event_id, request_id, actor, action, target, result, details_json, occurred_at)
               VALUES (?, ?, 'local_operator', 'artifact.import', ?, 'accepted', ?, ?)""",
            (
                str(uuid4()),
                str(uuid4()),
                record.artifact_id,
                json.dumps(
                    {"type": record.artifact_type, "sha256": record.sha256, "size_bytes": record.size_bytes},
                    separators=(",", ":"),
                ),
                utc_iso(),
            ),
        )

    @staticmethod
    def _record_from_row(row: dict[str, object]) -> ArtifactRecord:
        raw_metadata = json.loads(str(row["metadata_json"]))
        return ArtifactRecord(
            artifact_id=str(row["artifact_id"]),
            artifact_type=str(row["artifact_type"]),
            sha256=str(row["sha256"]),
            size_bytes=int(row["size_bytes"]),
            relative_path=str(row["relative_path"]),
            metadata=ApkMetadata(**raw_metadata),
            status=str(row["status"]),
            created_at=str(row["created_at"]),
        )

    def _content_path_for_hash(self, sha256: str) -> Path:
        if not SHA256_RE.fullmatch(sha256):
            raise ArtifactError("制品哈希无效")
        return self.storage_root / "sha256" / sha256[:2] / sha256[2:4] / sha256


def _find_android_build_tools() -> tuple[Path, Path]:
    roots = [Path(value) for name in ("ANDROID_SDK_ROOT", "ANDROID_HOME") if (value := os.environ.get(name))]
    for root in roots:
        build_tools = root / "build-tools"
        if not build_tools.is_dir():
            continue
        for directory in sorted((item for item in build_tools.iterdir() if item.is_dir()), key=lambda item: _version_key(item.name), reverse=True):
            aapt = directory / ("aapt.exe" if os.name == "nt" else "aapt")
            apksigner = directory / ("apksigner.bat" if os.name == "nt" else "apksigner")
            if aapt.is_file() and apksigner.is_file():
                return aapt, apksigner
    raise ArtifactError("未找到 Android SDK Build Tools；请设置 ANDROID_SDK_ROOT 并安装 Build Tools")


def _version_key(value: str) -> tuple[int, ...]:
    return tuple(int(part) if part.isdecimal() else 0 for part in value.split("."))


def _run_command(command: list[str]) -> str:
    completed = subprocess.run(command, check=False, capture_output=True, text=True, timeout=30, encoding="utf-8", errors="replace")
    if completed.returncode != 0:
        message = completed.stderr.strip() or completed.stdout.strip() or "unknown tool failure"
        raise ArtifactError(f"APK 解析或签名校验失败：{message[:500]}")
    return completed.stdout


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
