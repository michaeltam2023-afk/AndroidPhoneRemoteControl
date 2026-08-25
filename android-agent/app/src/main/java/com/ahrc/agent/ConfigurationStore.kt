package com.ahrc.agent

import android.content.Context
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import org.json.JSONArray
import org.json.JSONObject
import java.security.MessageDigest
import java.time.Instant

/** A validated configuration revision kept with its immediately preceding value. */
data class AgentConfiguration(
    val configId: String,
    val version: Int,
    val issuedAt: Instant,
    val payloadSha256: String,
    val payload: JSONObject,
) {
    fun toJson(): String = JSONObject().apply {
        put("config_id", configId)
        put("version", version)
        put("issued_at", issuedAt.toString())
        put("payload_sha256", payloadSha256)
        put("payload", payload)
    }.toString()
}

data class ConfigApplyOutcome(
    val configuration: AgentConfiguration,
    val alreadyApplied: Boolean,
)

class ConfigApplyException(
    val code: String,
    message: String,
) : IllegalArgumentException(message)

/**
 * Keeps the active revision and one rollback candidate in encrypted storage.
 * `commit()` is used from ConnectionService's IO scope, so a success receipt
 * is sent only after the whole replacement is durably committed.
 */
class ConfigurationStore(context: Context) {
    private val preferences = EncryptedSharedPreferences.create(
        context.applicationContext,
        "ahrc-agent-configuration",
        MasterKey.Builder(context.applicationContext).setKeyScheme(MasterKey.KeyScheme.AES256_GCM).build(),
        EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
        EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
    )

    fun loadCurrent(): AgentConfiguration? = preferences.getString(CURRENT_CONFIG, null)?.let(::parseStored)

    fun apply(configuration: AgentConfiguration): ConfigApplyOutcome {
        val current = loadCurrent()
        if (current != null && current.configId == configuration.configId) {
            if (current.version == configuration.version) {
                if (current.payloadSha256 == configuration.payloadSha256) return ConfigApplyOutcome(current, true)
                throw ConfigApplyException("VALIDATION_FAILED", "configuration version already exists with different content")
            }
            if (configuration.version < current.version) {
                throw ConfigApplyException("VALIDATION_FAILED", "configuration version is older than the active version")
            }
        }
        val editor = preferences.edit()
        current?.let { editor.putString(PREVIOUS_CONFIG, it.toJson()) }
        if (!editor.putString(CURRENT_CONFIG, configuration.toJson()).commit()) {
            throw ConfigApplyException("INTERNAL_ERROR", "could not atomically persist the configuration")
        }
        return ConfigApplyOutcome(configuration, false)
    }

    fun heartbeatSeconds(): Long = loadCurrent()?.payload?.optInt("heartbeat_seconds", DEFAULT_HEARTBEAT_SECONDS)?.toLong()
        ?: DEFAULT_HEARTBEAT_SECONDS.toLong()

    fun inventoryIntervalHours(): Long = loadCurrent()?.payload?.optInt("inventory_interval_hours", DEFAULT_INVENTORY_INTERVAL_HOURS)?.toLong()
        ?: DEFAULT_INVENTORY_INTERVAL_HOURS.toLong()

    fun logLevel(): String = loadCurrent()?.payload?.optString("log_level")?.takeIf { it in LOG_LEVELS } ?: DEFAULT_LOG_LEVEL

    private fun parseStored(raw: String): AgentConfiguration = runCatching { parseConfigApply(JSONObject(raw)) }.getOrElse {
        throw IllegalStateException("stored Agent configuration is invalid", it)
    }

    companion object {
        private const val CURRENT_CONFIG = "current_configuration"
        private const val PREVIOUS_CONFIG = "previous_configuration"
        const val DEFAULT_HEARTBEAT_SECONDS = 30
        const val DEFAULT_INVENTORY_INTERVAL_HOURS = 24
        const val DEFAULT_LOG_LEVEL = "INFO"
    }
}

/** Validates the PC's config.apply payload before it is persisted or activated. */
fun parseConfigApply(value: JSONObject): AgentConfiguration {
    val configId = value.optString("config_id")
    if (!CONFIG_ID.matches(configId)) throw ConfigApplyException("VALIDATION_FAILED", "config_id is invalid")
    val version = value.opt("version")
    if (version !is Int || version < 1) throw ConfigApplyException("VALIDATION_FAILED", "version is invalid")
    val issuedAt = runCatching { Instant.parse(value.getString("issued_at")) }.getOrElse {
        throw ConfigApplyException("VALIDATION_FAILED", "issued_at is invalid")
    }
    val payloadSha256 = value.optString("payload_sha256")
    if (!SHA256.matches(payloadSha256)) throw ConfigApplyException("VALIDATION_FAILED", "payload_sha256 is invalid")
    val payload = value.optJSONObject("payload") ?: throw ConfigApplyException("VALIDATION_FAILED", "payload must be an object")
    validateConfigurationPayload(payload)
    val actualHash = sha256(canonicalJson(payload))
    if (actualHash != payloadSha256) throw ConfigApplyException("VALIDATION_FAILED", "payload_sha256 does not match payload")
    return AgentConfiguration(configId, version, issuedAt, payloadSha256, JSONObject(payload.toString()))
}

private val LOG_LEVELS = setOf("DEBUG", "INFO", "WARNING", "ERROR")

private fun validateConfigurationPayload(payload: JSONObject) {
    val heartbeat = payload.opt("heartbeat_seconds")
    if (heartbeat !is Int || heartbeat !in 5..3_600) {
        throw ConfigApplyException("VALIDATION_FAILED", "heartbeat_seconds is invalid")
    }
    val interval = payload.opt("inventory_interval_hours")
    if (interval !is Int || interval !in 1..168) {
        throw ConfigApplyException("VALIDATION_FAILED", "inventory_interval_hours is invalid")
    }
    if (payload.optString("log_level") !in LOG_LEVELS) {
        throw ConfigApplyException("VALIDATION_FAILED", "log_level is invalid")
    }
    val scripts = payload.optJSONArray("allowed_script_ids")
        ?: throw ConfigApplyException("VALIDATION_FAILED", "allowed_script_ids is invalid")
    if (scripts.length() > 100) throw ConfigApplyException("VALIDATION_FAILED", "allowed_script_ids has too many values")
    val ids = (0 until scripts.length()).map {
        scripts.optString(it).takeIf { value -> value.isNotBlank() && value.length <= 128 }
            ?: throw ConfigApplyException("VALIDATION_FAILED", "allowed_script_ids is invalid")
    }
    if (ids.size != ids.toSet().size) throw ConfigApplyException("VALIDATION_FAILED", "allowed_script_ids contains duplicates")
}

/** Matches Python's json.dumps(..., sort_keys=True, separators=(",", ":"), ensure_ascii=False). */
fun canonicalJson(value: Any?): String = when (value) {
    null, JSONObject.NULL -> "null"
    is JSONObject -> value.keys().asSequence().toList().sorted().joinToString(prefix = "{", postfix = "}", separator = ",") { key ->
        "${JSONObject.quote(key)}:${canonicalJson(value.get(key))}"
    }
    is JSONArray -> (0 until value.length()).joinToString(prefix = "[", postfix = "]", separator = ",") { index ->
        canonicalJson(value.get(index))
    }
    is String -> JSONObject.quote(value)
    is Boolean -> value.toString()
    is Int, is Long -> value.toString()
    else -> throw ConfigApplyException("VALIDATION_FAILED", "payload contains an unsupported JSON value")
}

private fun sha256(value: String): String = MessageDigest.getInstance("SHA-256")
    .digest(value.toByteArray(Charsets.UTF_8))
    .joinToString("") { byte -> "%02x".format(byte) }

private val CONFIG_ID = Regex("[a-z][a-z0-9-]{0,63}")
private val SHA256 = Regex("[0-9a-f]{64}")
