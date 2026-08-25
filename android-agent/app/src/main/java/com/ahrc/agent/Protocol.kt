package com.ahrc.agent

import org.json.JSONArray
import org.json.JSONObject
import java.net.URI
import java.time.Instant
import java.util.UUID

const val PROTOCOL_VERSION = 1
const val AGENT_VERSION = "0.1.0"

data class PairingPayload(
    val controlPlaneUrl: String,
    val pairingId: String,
    val pairingSecret: String,
    val certificateFingerprint: String,
    val expiresAt: Instant?,
) {
    companion object {
        fun parse(raw: String): PairingPayload {
            val json = JSONObject(raw)
            val url = json.getString("control_plane_url")
            require(URI(url).scheme.equals("wss", ignoreCase = true)) { "控制端地址必须使用 wss://" }
            val fingerprint = json.getString("certificate_fingerprint").lowercase()
            require(fingerprint.matches(Regex("[0-9a-f]{64}"))) { "证书指纹必须为 64 位 SHA-256 十六进制字符串" }
            UUID.fromString(json.getString("pairing_id"))
            val expiresAt = json.optString("expires_at").takeIf { it.isNotBlank() }?.let(Instant::parse)
            return PairingPayload(url, json.getString("pairing_id"), json.getString("pairing_secret"), fingerprint, expiresAt)
        }
    }
}

data class AgentProfile(
    val controlPlaneUrl: String,
    val certificateFingerprint: String,
    val deviceId: String,
    val deviceCredential: String,
)

fun envelope(type: String, payload: JSONObject, deviceId: String? = null, requestId: String = UUID.randomUUID().toString()): String = JSONObject().apply {
    put("protocol_version", PROTOCOL_VERSION)
    put("message_id", UUID.randomUUID().toString())
    put("type", type)
    put("sent_at", Instant.now().toString())
    put("request_id", requestId)
    if (deviceId != null) put("device_id", deviceId)
    put("payload", payload)
}.toString()

/** Validates the PC's P2-A collection request before any local work begins. */
fun parseInventoryCollect(payload: JSONObject): Boolean {
    if (!payload.has("include_apps")) return true
    return payload.opt("include_apps") as? Boolean
        ?: throw IllegalArgumentException("inventory.collect include_apps must be a boolean")
}

fun JSONArray.toStringList(): List<String> = buildList {
    for (index in 0 until length()) add(getString(index))
}
