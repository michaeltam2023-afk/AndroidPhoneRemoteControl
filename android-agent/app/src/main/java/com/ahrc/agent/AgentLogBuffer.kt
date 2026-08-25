package com.ahrc.agent

import android.content.Context
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import org.json.JSONArray
import org.json.JSONObject
import java.time.Instant
import java.util.UUID

data class PendingAgentLogBatch(
    val eventIds: Set<String>,
    val entries: JSONArray,
)

/**
 * A small encrypted, durable outbox for P2-C structured Agent logs.
 *
 * Events remain queued until the PC acknowledges their log.batch request.
 * Re-sending an unacknowledged event is safe because its event_id is stable
 * and the PC performs idempotent insertion. The outbox is deliberately
 * bounded so a long offline period cannot consume unbounded application data.
 */
class AgentLogBuffer(context: Context) {
    private val preferences = EncryptedSharedPreferences.create(
        context.applicationContext,
        "ahrc-agent-log-buffer",
        MasterKey.Builder(context.applicationContext).setKeyScheme(MasterKey.KeyScheme.AES256_GCM).build(),
        EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
        EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
    )

    @Synchronized
    fun append(
        level: String,
        component: String,
        eventCode: String,
        message: String,
        minimumLevel: String,
        requestId: String = UUID.randomUUID().toString(),
        details: JSONObject = JSONObject(),
        taskId: String? = null,
    ): Boolean {
        if (!shouldRecord(level, minimumLevel)) return pendingByteCount() >= UPLOAD_THRESHOLD_BYTES
        val events = loadEvents()
        events.put(
            JSONObject().apply {
                put("event_id", UUID.randomUUID().toString())
                put("occurred_at", Instant.now().toString())
                put("level", level)
                put("component", component)
                put("request_id", requestId)
                put("task_id", taskId ?: JSONObject.NULL)
                put("event_code", eventCode)
                put("message", message.take(MAX_MESSAGE_CHARACTERS).ifBlank { "Agent event" })
                put("details", boundedDetails(details))
            },
        )
        trimToStorageLimit(events)
        persist(events)
        return events.toString().toByteArray(Charsets.UTF_8).size >= UPLOAD_THRESHOLD_BYTES
    }

    @Synchronized
    fun nextBatch(): PendingAgentLogBatch? {
        val events = loadEvents()
        if (events.length() == 0) return null
        val selected = JSONArray()
        val ids = linkedSetOf<String>()
        var bytes = 2 // []
        for (index in 0 until events.length()) {
            val event = events.optJSONObject(index) ?: continue
            val encoded = event.toString().toByteArray(Charsets.UTF_8)
            val nextSize = bytes + encoded.size + if (selected.length() == 0) 0 else 1
            if (selected.length() > 0 && nextSize > MAX_BATCH_BYTES) break
            // append() bounds every message; this is a guard for a manually
            // corrupted preference value and leaves the entry retryable.
            if (nextSize > MAX_BATCH_BYTES) break
            selected.put(event)
            ids.add(event.getString("event_id"))
            bytes = nextSize
        }
        return PendingAgentLogBatch(ids, selected).takeIf { it.eventIds.isNotEmpty() }
    }

    @Synchronized
    fun acknowledge(eventIds: Set<String>) {
        if (eventIds.isEmpty()) return
        val events = loadEvents()
        val retained = JSONArray()
        for (index in 0 until events.length()) {
            val event = events.optJSONObject(index) ?: continue
            if (event.optString("event_id") !in eventIds) retained.put(event)
        }
        persist(retained)
    }

    @Synchronized
    fun pendingByteCount(): Int = loadEvents().toString().toByteArray(Charsets.UTF_8).size

    private fun loadEvents(): JSONArray = preferences.getString(PENDING_EVENTS, null)?.let { raw ->
        runCatching { JSONArray(raw) }.getOrElse { JSONArray() }
    } ?: JSONArray()

    private fun persist(events: JSONArray) {
        // ConnectionService only calls this from its IO dispatcher. commit()
        // makes the ack-based removal durable before a future reconnect.
        preferences.edit().putString(PENDING_EVENTS, events.toString()).commit()
    }

    private fun trimToStorageLimit(events: JSONArray) {
        while (events.length() > 1 && events.toString().toByteArray(Charsets.UTF_8).size > MAX_PENDING_BYTES) {
            events.remove(0)
        }
    }

    private fun boundedDetails(details: JSONObject): JSONObject {
        if (details.toString().toByteArray(Charsets.UTF_8).size <= MAX_DETAILS_BYTES) return JSONObject(details.toString())
        return JSONObject().put("details_truncated", true)
    }

    private fun shouldRecord(level: String, minimumLevel: String): Boolean = levelRank(level) >= levelRank(minimumLevel)

    private fun levelRank(level: String): Int = when (level) {
        "DEBUG" -> 10
        "INFO" -> 20
        "WARNING" -> 30
        "ERROR" -> 40
        else -> 20
    }

    private companion object {
        const val PENDING_EVENTS = "pending_events"
        const val UPLOAD_THRESHOLD_BYTES = 64 * 1024
        const val MAX_BATCH_BYTES = 60 * 1024
        const val MAX_PENDING_BYTES = 512 * 1024
        const val MAX_DETAILS_BYTES = 8 * 1024
        const val MAX_MESSAGE_CHARACTERS = 4_096
    }
}
