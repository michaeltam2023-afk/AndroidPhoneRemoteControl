package com.ahrc.agent

import android.content.Context
import android.content.pm.PackageManager
import android.util.Base64
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.security.MessageDigest

/**
 * Sequential receiver for the P3-C WSS APK transfer messages.
 *
 * APK data is written only to the Agent's private cache.  A byte stream is
 * accepted only when every chunk is in order and its completed digest, size,
 * package, version and signing certificate agree with the persisted task.
 */
sealed class ArtifactTransferOutcome {
    data class Started(val record: AgentTaskRecord) : ArtifactTransferOutcome()
    data class Verified(val record: AgentTaskRecord, val apkFile: File) : ArtifactTransferOutcome()
    data class Failed(
        val record: AgentTaskRecord?,
        val artifactId: String?,
        val code: String,
        val message: String,
        val metadataVerification: JSONObject? = null,
    ) : ArtifactTransferOutcome()
    object Ignored : ArtifactTransferOutcome()
}

class ArtifactTransferReceiver(context: Context, private val taskStore: AgentTaskStore) {
    private val appContext = context.applicationContext
    private val transferRoot = File(appContext.cacheDir, "apk-transfers")
    private val activeTransfers = mutableMapOf<String, TransferState>()

    fun start(payload: JSONObject): ArtifactTransferOutcome {
        val taskId = payload.optString("task_id")
        val executionId = payload.optString("execution_id")
        val artifactId = payload.optString("artifact_id")
        val record = taskStore.findByExecutionId(executionId)
            ?: return ArtifactTransferOutcome.Failed(null, artifactId.takeIf { it.isNotBlank() }, "ARTIFACT_TRANSFER_INVALID", "No accepted install execution exists")
        if (record.kind != "app.install" || record.taskId != taskId || record.status in TERMINAL_TASK_STATES) {
            return failure(record, artifactId, "ARTIFACT_TRANSFER_INVALID", "Transfer start does not match an active install task")
        }
        val chunkSize = (payload.opt("chunk_size") as? Number)?.toInt()
        val totalChunks = (payload.opt("total_chunks") as? Number)?.toInt()
        val expectedChunks = ((record.sizeBytes ?: 0L) + MAX_CHUNK_BYTES - 1L) / MAX_CHUNK_BYTES
        if (
            chunkSize == null || chunkSize !in 1..MAX_CHUNK_BYTES || totalChunks == null || totalChunks <= 0 ||
            expectedChunks != totalChunks.toLong() || !metadataMatches(record, payload)
        ) {
            return failure(record, artifactId, "ARTIFACT_TRANSFER_INVALID", "Transfer manifest does not match the accepted APK task")
        }
        return try {
            activeTransfers.remove(executionId)?.close()
            transferRoot.mkdirs()
            val part = File(transferRoot, "${record.executionId}.apk.part")
            val completed = File(transferRoot, "${record.executionId}.apk")
            part.delete()
            completed.delete()
            val state = TransferState(record, part, completed, FileOutputStream(part, false), MessageDigest.getInstance("SHA-256"), chunkSize, totalChunks)
            activeTransfers[executionId] = state
            ArtifactTransferOutcome.Started(record)
        } catch (error: Exception) {
            failure(record, artifactId, "ARTIFACT_TRANSFER_IO_FAILED", "Could not create the private APK cache: ${error.javaClass.simpleName}")
        }
    }

    fun append(payload: JSONObject): ArtifactTransferOutcome {
        val executionId = payload.optString("execution_id")
        val state = activeTransfers[executionId]
            ?: return ArtifactTransferOutcome.Failed(taskStore.findByExecutionId(executionId), payload.optString("artifact_id"), "ARTIFACT_TRANSFER_SEQUENCE_INVALID", "No active APK transfer exists")
        val artifactId = payload.optString("artifact_id")
        val sequence = (payload.opt("sequence") as? Number)?.toInt()
        val totalChunks = (payload.opt("total_chunks") as? Number)?.toInt()
        val data = payload.optString("data_base64")
        if (
            payload.optString("task_id") != state.record.taskId || artifactId != state.record.artifactId ||
            payload.optString("sha256") != state.record.sha256 || sequence != state.nextSequence || totalChunks != state.totalChunks || data.isBlank()
        ) {
            return abort(state, "ARTIFACT_TRANSFER_SEQUENCE_INVALID", "APK chunk sequence or identity is invalid")
        }
        return try {
            val decoded = Base64.decode(data, Base64.NO_WRAP)
            val remaining = (state.record.sizeBytes ?: 0L) - state.receivedBytes
            if (decoded.isEmpty() || decoded.size > state.chunkSize || decoded.size.toLong() > remaining) {
                abort(state, "ARTIFACT_TRANSFER_SIZE_MISMATCH", "APK chunk size is invalid")
            } else {
                state.output.write(decoded)
                state.digest.update(decoded)
                state.receivedBytes += decoded.size.toLong()
                state.nextSequence += 1
                ArtifactTransferOutcome.Ignored
            }
        } catch (error: Exception) {
            abort(state, "ARTIFACT_TRANSFER_INVALID", "APK chunk Base64 data is invalid")
        }
    }

    fun complete(payload: JSONObject): ArtifactTransferOutcome {
        val executionId = payload.optString("execution_id")
        val state = activeTransfers[executionId]
            ?: return ArtifactTransferOutcome.Failed(taskStore.findByExecutionId(executionId), payload.optString("artifact_id"), "ARTIFACT_TRANSFER_SEQUENCE_INVALID", "No active APK transfer exists")
        val expectedSize = state.record.sizeBytes ?: 0L
        if (
            payload.optString("task_id") != state.record.taskId || payload.optString("artifact_id") != state.record.artifactId ||
            payload.optString("sha256") != state.record.sha256 || (payload.opt("size_bytes") as? Number)?.toLong() != expectedSize ||
            (payload.opt("total_chunks") as? Number)?.toInt() != state.totalChunks || state.nextSequence != state.totalChunks || state.receivedBytes != expectedSize
        ) {
            return abort(state, "ARTIFACT_TRANSFER_SIZE_MISMATCH", "APK transfer did not receive the expected byte count")
        }
        return try {
            state.output.flush()
            state.output.fd.sync()
            state.close()
            activeTransfers.remove(executionId)
            val actualSha256 = state.digest.digest().joinToString("") { "%02x".format(it.toInt() and 0xff) }
            if (actualSha256 != state.record.sha256) {
                state.partFile.delete()
                return failure(state.record, state.record.artifactId, "ARTIFACT_TRANSFER_HASH_MISMATCH", "APK SHA-256 verification failed")
            }
            val archiveVerification = verifyArchive(state.record, state.partFile)
            if (!archiveVerification.matches) {
                state.partFile.delete()
                return failure(
                    state.record,
                    state.record.artifactId,
                    "ARTIFACT_TRANSFER_METADATA_MISMATCH",
                    archiveVerification.message,
                    archiveVerification.details,
                )
            }
            if (!state.partFile.renameTo(state.apkFile)) {
                state.partFile.delete()
                return failure(state.record, state.record.artifactId, "ARTIFACT_TRANSFER_IO_FAILED", "Could not finalize the verified APK cache")
            }
            ArtifactTransferOutcome.Verified(state.record, state.apkFile)
        } catch (error: Exception) {
            abort(state, "ARTIFACT_TRANSFER_IO_FAILED", "Could not finalize the APK transfer: ${error.javaClass.simpleName}")
        }
    }

    private fun metadataMatches(record: AgentTaskRecord, payload: JSONObject): Boolean =
        record.artifactId == payload.optString("artifact_id") &&
            record.sha256 == payload.optString("sha256") &&
            record.sizeBytes == (payload.opt("size_bytes") as? Number)?.toLong() &&
            record.packageName == payload.optString("package_name") &&
            record.versionName == payload.optString("version_name") &&
            record.versionCode == (payload.opt("version_code") as? Number)?.toLong() &&
            record.certificateSha256 == payload.optString("certificate_sha256")

    @Suppress("DEPRECATION")
    private fun verifyArchive(record: AgentTaskRecord, apkFile: File): ArchiveVerification {
        val expected = JSONObject().apply {
            put("package_name", record.packageName)
            put("version_name", record.versionName)
            put("version_code", record.versionCode)
            put("certificate_sha256", record.certificateSha256)
        }
        val archive = runCatching {
            // Some Android 10 vendor builds leave signingInfo empty for APK archives even
            // when GET_SIGNING_CERTIFICATES is requested. Request the legacy field as a
            // compatibility fallback, while still preferring the modern signing API.
            appContext.packageManager.getPackageArchiveInfo(
                apkFile.absolutePath,
                PackageManager.GET_SIGNING_CERTIFICATES or PackageManager.GET_SIGNATURES,
            )
        }.getOrNull()
            ?: return ArchiveVerification(
                matches = false,
                message = "Android could not parse APK archive metadata",
                details = JSONObject().apply {
                    put("expected", expected)
                    put("actual", JSONObject())
                    put("mismatches", org.json.JSONArray().put("archive_parse"))
                },
            )
        val certificateDigests = ApkCertificateDigests.resolve(
            archive.signingInfo?.apkContentsSigners?.map { signer -> signer.toByteArray() }.orEmpty(),
            archive.signatures?.map { signature -> signature.toByteArray() }.orEmpty(),
        )
        val actual = JSONObject().apply {
            put("package_name", archive.packageName)
            put("version_name", archive.versionName)
            put("version_code", archive.longVersionCode)
            put("certificate_sha256", org.json.JSONArray(certificateDigests))
        }
        val mismatches = buildList {
            if (archive.packageName != record.packageName) add("package_name")
            if (archive.versionName != record.versionName) add("version_name")
            if (archive.longVersionCode != record.versionCode) add("version_code")
            if (record.certificateSha256 !in certificateDigests) add("certificate_sha256")
        }
        return ArchiveVerification(
            matches = mismatches.isEmpty(),
            message = if (mismatches.isEmpty()) {
                "APK archive metadata verification succeeded"
            } else {
                "APK metadata does not match the accepted task: ${mismatches.joinToString(", ")}"
            },
            details = JSONObject().apply {
                put("expected", expected)
                put("actual", actual)
                put("mismatches", org.json.JSONArray(mismatches))
            },
        )
    }

    private fun abort(state: TransferState, code: String, message: String): ArtifactTransferOutcome {
        activeTransfers.remove(state.record.executionId)
        state.close()
        state.partFile.delete()
        return failure(state.record, state.record.artifactId, code, message)
    }

    private fun failure(
        record: AgentTaskRecord,
        artifactId: String?,
        code: String,
        message: String,
        metadataVerification: JSONObject? = null,
    ) = ArtifactTransferOutcome.Failed(record, artifactId?.takeIf { it.isNotBlank() }, code, message, metadataVerification)

    private data class ArchiveVerification(
        val matches: Boolean,
        val message: String,
        val details: JSONObject,
    )

    private data class TransferState(
        val record: AgentTaskRecord,
        val partFile: File,
        val apkFile: File,
        val output: FileOutputStream,
        val digest: MessageDigest,
        val chunkSize: Int,
        val totalChunks: Int,
        var nextSequence: Int = 0,
        var receivedBytes: Long = 0L,
    ) {
        fun close() = runCatching { output.close() }
    }

    companion object {
        private const val MAX_CHUNK_BYTES = 180 * 1024
        private val TERMINAL_TASK_STATES = setOf("succeeded", "failed", "cancelled")
    }
}

/**
 * Resolves APK signing certificate digests from PackageInfo's two API shapes.
 *
 * Android P introduced signingInfo, but some vendor PackageManager
 * implementations do not populate it for package archives. On those devices,
 * the deprecated signatures field remains the only available representation.
 */
internal object ApkCertificateDigests {
    fun resolve(modernSigners: List<ByteArray>, legacySignatures: List<ByteArray>): List<String> =
        (modernSigners.ifEmpty { legacySignatures })
            .map(::sha256)
            .distinct()
            .sorted()

    private fun sha256(certificate: ByteArray): String =
        MessageDigest.getInstance("SHA-256").digest(certificate).joinToString("") { "%02x".format(it.toInt() and 0xff) }
}
