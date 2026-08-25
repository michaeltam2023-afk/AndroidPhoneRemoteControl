import hashlib
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from ahrc.artifacts import ArtifactError, ArtifactService
from ahrc.database import Database


def apk_tool_output(command):
    if "aapt" in command[0]:
        return "\n".join(
            [
                "package: name='com.example.release' versionCode='42' versionName='4.2.0'",
                "application-label:'Example Release'",
            ]
        )
    return "Signer #1 certificate SHA-256 digest: " + "c" * 64


class ArtifactTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.database = Database(root / "ahrc.sqlite3")
        await self.database.initialize()
        self.storage_root = root / "artifacts"
        self.source = root / "example.apk"
        with zipfile.ZipFile(self.source, "w") as archive:
            archive.writestr("AndroidManifest.xml", b"binary-manifest-placeholder")
            archive.writestr("classes.dex", b"dex-placeholder")
        self.service = ArtifactService(self.database, self.storage_root, apk_tool_output)
        self.toolchain = patch("ahrc.artifacts._find_android_build_tools", return_value=(Path("aapt"), Path("apksigner")))
        self.toolchain.start()

    async def asyncTearDown(self):
        self.toolchain.stop()
        await self.database.close()
        self.tempdir.cleanup()

    async def test_import_hashes_parses_and_deduplicates_apk_content(self):
        first = await self.service.import_apk(self.source)
        second = await self.service.import_apk(self.source)
        expected_hash = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.assertEqual(first.artifact_id, second.artifact_id)
        self.assertEqual(first.sha256, expected_hash)
        self.assertEqual((first.metadata.package_name, first.metadata.version_name, first.metadata.version_code), ("com.example.release", "4.2.0", 42))
        self.assertEqual(first.metadata.certificate_sha256, "c" * 64)
        content = self.service.content_path(first)
        self.assertTrue(content.is_file())
        self.assertEqual(content.read_bytes(), self.source.read_bytes())
        content.unlink()
        restored = await self.service.import_apk(self.source)
        self.assertEqual(restored.artifact_id, first.artifact_id)
        self.assertEqual(content.read_bytes(), self.source.read_bytes())
        artifacts = await self.service.list_artifacts("apk")
        self.assertEqual([artifact.artifact_id for artifact in artifacts], [first.artifact_id])
        transferred = b"".join([chunk async for chunk in self.service.provider().iter_chunks(first.artifact_id, chunk_size=8)])
        self.assertEqual(transferred, self.source.read_bytes())
        audit_count = await self.database.fetchone("SELECT COUNT(*) AS count FROM audit_events WHERE action='artifact.import'")
        self.assertEqual(audit_count["count"], 3)

    async def test_invalid_archive_is_rejected_before_any_artifact_row_is_created(self):
        invalid = Path(self.tempdir.name) / "not-an-apk.apk"
        invalid.write_bytes(b"not a zip archive")
        with self.assertRaisesRegex(ArtifactError, "有效 APK"):
            await self.service.import_apk(invalid)
        count = await self.database.fetchone("SELECT COUNT(*) AS count FROM artifacts")
        self.assertEqual(count["count"], 0)
