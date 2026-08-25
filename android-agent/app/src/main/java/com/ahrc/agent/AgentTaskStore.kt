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

private val PACKAGE_NAME = Regex("[A-Za-z][A-Za-z0-9_]*(?:\\.[A-Za-z][A-Za-z0-9_]*)+")
private val TERMINAL_TASK_STATES = setOf("succeeded", "failed", "cancelled")
