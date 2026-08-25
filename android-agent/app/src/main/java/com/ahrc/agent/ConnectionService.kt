package com.ahrc.agent

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.net.ConnectivityManager
import android.net.ConnectivityManager.NetworkCallback
import android.net.Network
import android.os.Build
import android.os.IBinder
import android.util.Log
import androidx.core.app.NotificationCompat
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONObject
import java.time.Duration
import java.time.Instant
import java.util.concurrent.TimeUnit
import javax.net.ssl.HostnameVerifier
import kotlin.random.Random

class ConnectionService : Service() {
    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var connectionJob: Job? = null
    private var connectivityManager: ConnectivityManager? = null
    private var networkCallback: NetworkCallback? = null
    private val serviceStartedAt = Instant.now()

    @Volatile
    private var activeWebSocket: WebSocket? = null

    @Volatile
    private var activeCloseSignal: CompletableDeferred<Unit>? = null

    override fun onCreate() {
        super.onCreate()
        connectivityManager = getSystemService(ConnectivityManager::class.java)
        networkCallback = object : NetworkCallback() {
            override fun onAvailable(network: Network) = requestReconnect()

            override fun onLost(network: Network) = requestReconnect()
        }.also { callback ->
            connectivityManager?.registerDefaultNetworkCallback(callback)
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        startForeground(NOTIFICATION_ID, connectionNotification("正在连接"))
        connectionJob?.cancel()
        connectionJob = serviceScope.launch {
            val profile = SecureSessionStore(this@ConnectionService).load() ?: run {
                stopSelf(startId)
                return@launch
            }
            reconnectLoop(profile)
        }
        return START_STICKY
    }

    override fun onDestroy() {
        connectionJob?.cancel()
        requestReconnect()
        networkCallback?.let { callback -> connectivityManager?.unregisterNetworkCallback(callback) }
        networkCallback = null
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private suspend fun reconnectLoop(profile: AgentProfile) {
        var attempt = 0
        while (serviceScope.isActive) {
            updateNotification("正在连接")
            maintainConnection(profile)
            attempt += 1
            updateNotification("正在重连")
            delay(backoffMillis(attempt))
        }
    }

    private suspend fun maintainConnection(profile: AgentProfile) {
        val (sslContext, trustManager) = pinnedSslContext(profile.certificateFingerprint)
        val closed = CompletableDeferred<Unit>()
        val client = OkHttpClient.Builder()
            .sslSocketFactory(sslContext.socketFactory, trustManager)
            // The saved profile pins the server leaf certificate. This keeps
            // a paired device reconnectable when the PC receives a different
            // LAN address than the one originally placed in the certificate
            // SAN; the pinned fingerprint remains the peer identity check.
            .hostnameVerifier(HostnameVerifier { _, _ -> true })
            // A TCP socket can survive a Wi-Fi transition without reporting an
            // error. WebSocket pings bound the time spent on that stale route.
            .pingInterval(15, TimeUnit.SECONDS)
            .build()
        val websocket = client.newWebSocket(Request.Builder().url(profile.controlPlaneUrl).build(), object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                updateNotification("已连接")
                webSocket.send(
                    envelope(
                        "agent.hello",
                        JSONObject().apply {
                            put("device_credential", profile.deviceCredential)
                            put("agent_version", AGENT_VERSION)
                            put("capabilities", CapabilityDiagnostics(this@ConnectionService).availableCapabilities())
                        },
                        profile.deviceId,
                    ),
                )
                serviceScope.launch {
                    while (closed.isActive) {
                        delay(30_000)
                        if (!webSocket.send(envelope("session.heartbeat", JSONObject(), profile.deviceId))) {
                            closed.complete(Unit)
                        }
                    }
                }
                serviceScope.launch {
                    sendInventoryReport(webSocket, profile, includeApps = true, closed = closed)
                    while (closed.isActive) {
                        delay(Duration.ofHours(24).toMillis())
                        if (closed.isActive) sendInventoryReport(webSocket, profile, includeApps = true, closed = closed)
                    }
                }
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                val message = runCatching { JSONObject(text) }.getOrElse {
                    Log.w(TAG, "Ignoring invalid control-plane JSON", it)
                    return
                }
                when (message.optString("type")) {
                    "inventory.collect" -> {
                        val requestId = message.optString("request_id")
                        if (requestId.isBlank()) return
                        val payload = message.optJSONObject("payload") ?: JSONObject()
                        val includeApps = runCatching { parseInventoryCollect(payload) }.getOrElse { error ->
                            Log.w(TAG, "Ignoring invalid inventory.collect request", error)
                            return
                        }
                        serviceScope.launch {
                            sendInventoryReport(webSocket, profile, includeApps, requestId, closed)
                        }
                    }
                    "error" -> closed.complete(Unit)
                }
            }

            override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                closed.complete(Unit)
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                closed.complete(Unit)
            }
        })
        activeWebSocket = websocket
        activeCloseSignal = closed
        try {
            closed.await()
        } finally {
            if (activeWebSocket === websocket) activeWebSocket = null
            if (activeCloseSignal === closed) activeCloseSignal = null
            websocket.cancel()
            client.dispatcher.executorService.shutdown()
        }
    }

    /** Ends the current socket so the reconnect loop immediately opens a fresh route. */
    private fun requestReconnect() {
        activeCloseSignal?.complete(Unit)
        activeWebSocket?.cancel()
    }

    private fun sendInventoryReport(
        webSocket: WebSocket,
        profile: AgentProfile,
        includeApps: Boolean,
        requestId: String = java.util.UUID.randomUUID().toString(),
        closed: CompletableDeferred<Unit>,
    ) {
        val report = runCatching { InventoryCollector(this, serviceStartedAt).collect(includeApps) }.getOrElse { error ->
            Log.e(TAG, "Inventory collection failed", error)
            return
        }
        if (!webSocket.send(envelope("inventory.report", report, profile.deviceId, requestId))) {
            closed.complete(Unit)
        }
    }

    private fun backoffMillis(attempt: Int): Long {
        val base = BACKOFF_SECONDS[minOf(attempt - 1, BACKOFF_SECONDS.lastIndex)] * 1_000L
        return minOf(60_000L, base + Random.nextLong(0, base / 4 + 1))
    }

    private fun connectionNotification(status: String): Notification {
        ensureChannel()
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.stat_sys_upload)
            .setContentTitle("AHRC Agent")
            .setContentText(status)
            .setOngoing(true)
            .build()
    }

    private fun updateNotification(status: String) {
        (getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager).notify(NOTIFICATION_ID, connectionNotification(status))
    }

    private fun ensureChannel() {
        if (Build.VERSION.SDK_INT >= 26) {
            (getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager).createNotificationChannel(
                NotificationChannel(CHANNEL_ID, "AHRC Agent", NotificationManager.IMPORTANCE_LOW),
            )
        }
    }

    companion object {
        private const val CHANNEL_ID = "ahrc_connection"
        private const val NOTIFICATION_ID = 1001
        private const val TAG = "AhrcConnection"
        private val BACKOFF_SECONDS = longArrayOf(1, 2, 4, 8, 16, 30, 60)

        fun start(context: Context) {
            val intent = Intent(context, ConnectionService::class.java)
            if (Build.VERSION.SDK_INT >= 26) context.startForegroundService(intent) else context.startService(intent)
        }
    }
}
