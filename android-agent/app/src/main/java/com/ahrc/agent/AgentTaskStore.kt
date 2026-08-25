package com.ahrc.agent

import android.content.Context
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import org.json.JSONArray
import org.json.JSONObject
import java.time.Instant
import java.util.UUID

private const val TASKS_KEY = "task_records"

/** The only P3-B command accepted by the ordinary, non-root Agent. */
data class AppUninstallDispatch(
    val taskId: String,
    val executionId: String,
    val idempotencyKey: String,
    val timeoutSeconds: Int,
    val packageName: String,
)

/** A P3-C install task always carries the metadata verified by the PC's P3-A importer. */
data class AppInstallDispatch(
    val taskId: String,
    val executionId: String,
    val idempotencyKey: String,
    val timeoutSeconds: Int,
    val artifactId: String,
    val sha256: String,
    val sizeBytes: Long,
    val packageName: String,
    val versionName: String,
    val versionCode: Long,
    val certificateSha256: String,
)

data class AgentTaskRecord(
    val taskId: String,
    val executionId: String,
    val idempotencyKey: String,
    val requestId: String,
    val timeoutSeconds: Int,
    val packageName: String,
    val status: String,
    val acceptedAt: String,
    val updatedAt: String,
    val completedAt: String? = null,
    val errorCode: String? = null,
    val errorMessage: String? = null,
    val result: JSONObject = JSONObject(),
    val kind: String = "app.uninstall",
    val artifactId: String? = null,
    val sha256: String? = null,
    val sizeBytes: Long? = null,
    val versionName: String? = null,
    val versionCode: Long? = null,
    val certificateSha256: String? = null,
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("task_id", taskId)
        put("execution_id", executionId)
        put("idempotency_key", idempotencyKey)
        put("request_id", requestId)
        put("timeout_seconds", timeoutSeconds)
        put("package_name", packageName)
        put("status", status)
        put("accepted_at", acceptedAt)
        put("updated_at", updatedAt)
        if (completedAt != null) put("completed_at", completedAt)
        if (errorCode != null) put("error_code", errorCode)
        if (errorMessage != null) put("error_message", errorMessage)
        put("result", result)
        put("kind", kind)
        if (artifactId != null) put("artifact_id", artifactId)
        if (sha256 != null) put("sha256", sha256)
        if (sizeBytes != null) put("size_bytes", sizeBytes)
        if (versionName != null) put("version_name", versionName)
        if (versionCode != null) put("version_code", versionCode)
        if (certificateSha256 != null) put("certificate_sha256", certificateSha256)
    }

    companion object {
        fun parse(value: JSONObject): AgentTaskRecord = AgentTaskRecord(
            taskId = value.getString("task_id"),
            executionId = value.getString("execution_id"),
            idempotencyKey = value.getString("idempotency_key"),
            requestId = value.getString("request_id"),
            timeoutSeconds = value.getInt("timeout_seconds"),
            packageName = value.getString("package_name"),
            status = value.getString("status"),
            acceptedAt = value.getString("accepted_at"),
            updatedAt = value.getString("updated_at"),
            completedAt = value.optString("completed_at").takeIf { it.isNotBlank() },
            errorCode = value.optString("error_code").takeIf { it.isNotBlank() },
            errorMessage = value.optString("error_message").takeIf { it.isNotBlank() },
            result = value.optJSONObject("result") ?: JSONObject(),
            kind = value.optString("kind", "app.uninstall"),
            artifactId = value.optString("artifact_id").takeIf { it.isNotBlank() },
            sha256 = value.optString("sha256").takeIf { it.isNotBlank() },
            sizeBytes = value.opt("size_bytes")?.let { (it as? Number)?.toLong() },
            versionName = value.optString("version_name").takeIf { it.isNotBlank() },
            versionCode = value.opt("version_code")?.let { (it as? Number)?.toLong() },
            certificateSha256 = value.optString("certificate_sha256").takeIf { it.isNotBlank() },
        )
    }
}

/**
 * Persists task identity and the Android package-installer checkpoint in
 * Keystore-backed storage.  A repeated idempotency key is therefore reported
 * again rather than starting a second destructive package operation.
 */
class AgentTaskStore(context: Context) {
    private val preferences = EncryptedSharedPreferences.create(
        context.applicationContext,
        "ahrc-agent-tasks",
        MasterKey.Builder(context.applicationContext).setKeyScheme(MasterKey.KeyScheme.AES256_GCM).build(),
        EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
        EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
    )

    fun findByExecutionId(executionId: String): AgentTaskRecord? = records().firstOrNull { it.executionId == executionId }

    fun findByIdempotencyKey(idempotencyKey: String): AgentTaskRecord? = records().firstOrNull { it.idempotencyKey == idempotencyKey }

    fun records(): List<AgentTaskRecord> = readArray().map { AgentTaskRecord.parse(it) }

    fun create(dispatch: AppUninstallDispatch, requestId: String): AgentTaskRecord {
        findByIdempotencyKey(dispatch.idempotencyKey)?.let { return it }
        val now = Instant.now().toString()
        val record = AgentTaskRecord(
            taskId = dispatch.taskId,
            executionId = dispatch.executionId,
            idempotencyKey = dispatch.idempotencyKey,
            requestId = requestId,
            timeoutSeconds = dispatch.timeoutSeconds,
            packageName = dispatch.packageName,
            status = "accepted",
            acceptedAt = now,
            updatedAt = now,
        )
        write(records() + record)
        return record
    }

    fun create(dispatch: AppInstallDispatch, requestId: String): AgentTaskRecord {
        findByIdempotencyKey(dispatch.idempotencyKey)?.let { return it }
        val now = Instant.now().toString()
        val record = AgentTaskRecord(
            taskId = dispatch.taskId,
            executionId = dispatch.executionId,
            idempotencyKey = dispatch.idempotencyKey,
            requestId = requestId,
            timeoutSeconds = dispatch.timeoutSeconds,
            packageName = dispatch.packageName,
            status = "accepted",
            acceptedAt = now,
            updatedAt = now,
            kind = "app.install",
            artifactId = dispatch.artifactId,
            sha256 = dispatch.sha256,
            sizeBytes = dispatch.sizeBytes,
            versionName = dispatch.versionName,
            versionCode = dispatch.versionCode,
            certificateSha256 = dispatch.certificateSha256,
        )
        write(records() + record)
        return record
    }

    fun updateStatus(executionId: String, status: String): AgentTaskRecord? = replace(executionId) { current ->
        if (current.status in TERMINAL_TASK_STATES) current else current.copy(status = status, updatedAt = Instant.now().toString())
    }

    fun complete(
        executionId: String,
        status: String,
        errorCode: String? = null,
        errorMessage: String? = null,
        result: JSONObject = JSONObject(),
    ): AgentTaskRecord? = replace(executionId) { current ->
        if (current.status in TERMINAL_TASK_STATES) {
            current
        } else {
            current.copy(
                status = status,
                updatedAt = Instant.now().toString(),
                completedAt = Instant.now().toString(),
                errorCode = errorCode,
                errorMessage = errorMessage,
                result = JSONObject(result.toString()),
            )
        }
    }

    private fun replace(executionId: String, transform: (AgentTaskRecord) -> AgentTaskRecord): AgentTaskRecord? {
        val values = records()
        val index = values.indexOfFirst { it.executionId == executionId }
        if (index < 0) return null
        val updated = transform(values[index])
        if (updated !== values[index]) write(values.toMutableList().apply { set(index, updated) })
        return updated
    }

    private fun readArray(): List<JSONObject> {
        val raw = preferences.getString(TASKS_KEY, null) ?: return emptyList()
        return runCatching {
            val values = JSONArray(raw)
            List(values.length()) { index -> values.getJSONObject(index) }
        }.getOrDefault(emptyList())
    }

    private fun write(values: List<AgentTaskRecord>) {
        val array = JSONArray()
        // P3-B supports a small device fleet.  Keep enough finished records to
        // reconcile a reconnect while bounding encrypted preference growth.
        values.takeLast(MAX_STORED_TASKS).forEach { array.put(it.toJson()) }
        check(preferences.edit().putString(TASKS_KEY, array.toString()).commit()) { "could not persist task state" }
    }

    companion object {
        private val TERMINAL_TASK_STATES = setOf("succeeded", "failed", "cancelled")
        private const val MAX_STORED_TASKS = 200
    }
}

fun parseAppUninstallDispatch(payload: JSONObject): AppUninstallDispatch {
    require(payload.optString("kind") == "app.uninstall") { "task.dispatch kind is unsupported" }
    val taskId = payload.optString("task_id")
    val executionId = payload.optString("execution_id")
    val idempotencyKey = payload.optString("idempotency_key")
    listOf(taskId, executionId, idempotencyKey).forEach { UUID.fromString(it) }
    val timeoutSeconds = payload.opt("timeout_seconds") as? Int
        ?: throw IllegalArgumentException("task.dispatch timeout_seconds is invalid")
    require(timeoutSeconds in 30..3_600) { "task.dispatch timeout_seconds is invalid" }
    val parameters = payload.optJSONObject("parameters") ?: throw IllegalArgumentException("task.dispatch parameters are invalid")
    val packageName = parameters.optString("package_name")
    require(PACKAGE_NAME.matches(packageName)) { "task.dispatch package_name is invalid" }
    return AppUninstallDispatch(taskId, executionId, idempotencyKey, timeoutSeconds, packageName)
}

fun parseAppInstallDispatch(payload: JSONObject): AppInstallDispatch {
    require(payload.optString("kind") == "app.install") { "task.dispatch kind is unsupported" }
    val taskId = payload.optString("task_id")
    val executionId = payload.optString("execution_id")
    val idempotencyKey = payload.optString("idempotency_key")
    listOf(taskId, executionId, idempotencyKey).forEach { UUID.fromString(it) }
    val timeoutSeconds = payload.opt("timeout_seconds") as? Int
        ?: throw IllegalArgumentException("task.dispatch timeout_seconds is invalid")
    require(timeoutSeconds in 30..3_600) { "task.dispatch timeout_seconds is invalid" }
    val parameters = payload.optJSONObject("parameters") ?: throw IllegalArgumentException("task.dispatch parameters are invalid")
    val artifactId = parameters.optString("artifact_id")
    UUID.fromString(artifactId)
    val sha256 = parameters.optString("sha256")
    val certificateSha256 = parameters.optString("certificate_sha256")
    require(SHA256.matches(sha256) && SHA256.matches(certificateSha256)) { "task.dispatch APK hash is invalid" }
    val sizeBytes = (parameters.opt("size_bytes") as? Number)?.toLong()
        ?: throw IllegalArgumentException("task.dispatch APK size is invalid")
    require(sizeBytes > 0L) { "task.dispatch APK size is invalid" }
    val packageName = parameters.optString("package_name")
    require(PACKAGE_NAME.matches(packageName)) { "task.dispatch package_name is invalid" }
    val versionName = parameters.optString("version_name")
    require(versionName.isNotBlank() && versionName.length <= 255) { "task.dispatch version_name is invalid" }
    val versionCode = (parameters.opt("version_code") as? Number)?.toLong()
        ?: throw IllegalArgumentException("task.dispatch version_code is invalid")
    require(versionCode >= 0L) { "task.dispatch version_code is invalid" }
    return AppInstallDispatch(
        taskId, executionId, idempotencyKey, timeoutSeconds, artifactId, sha256, sizeBytes,
        packageName, versionName, versionCode, certificateSha256,
    )
}

private val PACKAGE_NAME = Regex("[A-Za-z][A-Za-z0-9_]*(?:\\.[A-Za-z][A-Za-z0-9_]*)+")
private val SHA256 = Regex("[0-9a-f]{64}")
private val TERMINAL_TASK_STATES = setOf("succeeded", "failed", "cancelled")
