package com.ahrc.agent

import android.content.Context
import android.os.Build
import kotlinx.coroutines.delay
import kotlinx.coroutines.suspendCancellableCoroutine
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONArray
import org.json.JSONObject
import java.time.Instant
import java.util.concurrent.TimeUnit
import javax.net.ssl.HostnameVerifier
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException

class PairingClient(private val context: Context, private val identity: DeviceIdentity) {
    suspend fun requestApproval(pairing: PairingPayload): AgentProfile {
        val (sslContext, trustManager) = pinnedSslContext(pairing.certificateFingerprint)
        val client = OkHttpClient.Builder()
            .sslSocketFactory(sslContext.socketFactory, trustManager)
            // The QR payload pins the exact DER SHA-256 of the server leaf
            // certificate. That authenticates the peer more strongly than a
            // hostname check and keeps a pairing QR usable when the PC's LAN
            // address changes after its local certificate was first created.
            .hostnameVerifier(HostnameVerifier { _, _ -> true })
            .build()
        // Older QR payloads didn't include expiry. The server still enforces
        // its five-minute TTL; this fallback only bounds local reconnects.
        val deadline = pairing.expiresAt ?: Instant.now().plusSeconds(PAIRING_TTL_SECONDS)
        var lastFailure: Throwable? = null
        try {
            while (Instant.now().isBefore(deadline)) {
                try {
                    return requestApprovalOnce(pairing, client)
                } catch (error: PairingRequestRejectedException) {
                    throw error
                } catch (error: Throwable) {
                    lastFailure = error
                    val remaining = deadline.toEpochMilli() - Instant.now().toEpochMilli()
                    if (remaining > 0) delay(minOf(RETRY_DELAY_MILLIS, remaining))
                }
            }
            throw IllegalStateException("配对请求已过期", lastFailure)
        } finally {
            client.dispatcher.executorService.shutdown()
            client.connectionPool.evictAll()
        }
    }

    private suspend fun requestApprovalOnce(pairing: PairingPayload, client: OkHttpClient): AgentProfile = suspendCancellableCoroutine { continuation ->
        val request = Request.Builder().url(pairing.controlPlaneUrl).build()
        lateinit var socket: WebSocket
        socket = client.newWebSocket(request, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                val hardware = JSONObject().apply {
                    put("brand", Build.MANUFACTURER)
                    put("model", Build.MODEL)
                    put("device_code", Build.DEVICE)
                    put("android_version", Build.VERSION.RELEASE)
                    put("api_level", Build.VERSION.SDK_INT)
                }
                val capabilities = JSONArray(CapabilityDiagnostics(context).availableCapabilities())
                webSocket.send(
                    envelope(
                        "pairing.request",
                        JSONObject().apply {
                            put("pairing_id", pairing.pairingId)
                            put("pairing_secret", pairing.pairingSecret)
                            put("public_key", identity.publicKeyPem())
                            put("hardware_summary", hardware)
                            put("capabilities", capabilities)
                        },
                    ),
                )
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                try {
                    val envelope = JSONObject(text)
                    val profile: AgentProfile? = when (envelope.getString("type")) {
                        "pairing.pending" -> null
                        "pairing.approved" -> {
                            val payload = envelope.getJSONObject("payload")
                            AgentProfile(
                                pairing.controlPlaneUrl,
                                pairing.certificateFingerprint,
                                payload.getString("device_id"),
                                payload.getString("device_credential"),
                            )
                        }
                        "error" -> throw PairingRequestRejectedException(envelope.getJSONObject("payload").optString("message", "配对被拒绝"))
                        else -> null
                    }
                    if (profile != null && continuation.isActive) {
                        continuation.resume(profile)
                        webSocket.close(1000, "provisioned")
                    }
                } catch (error: Throwable) {
                    if (continuation.isActive) continuation.resumeWithException(error)
                }
            }

            override fun onFailure(webSocket: WebSocket, throwable: Throwable, response: Response?) {
                if (continuation.isActive) continuation.resumeWithException(throwable)
            }
        })
        continuation.invokeOnCancellation { socket.cancel() }
    }

    private class PairingRequestRejectedException(message: String) : IllegalStateException(message)

    private companion object {
        const val PAIRING_TTL_SECONDS = 5 * 60L
        const val RETRY_DELAY_MILLIS = 2_000L
    }
}
