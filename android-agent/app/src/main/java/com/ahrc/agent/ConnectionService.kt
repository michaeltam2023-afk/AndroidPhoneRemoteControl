package com.ahrc.agent

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageInstaller
import android.net.ConnectivityManager
import android.net.ConnectivityManager.NetworkCallback
import android.net.Network
import android.os.Build
import android.os.IBinder
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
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
import java.time.Instant
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit
import javax.net.ssl.HostnameVerifier
import kotlin.random.Random

class ConnectionService : Service() {
    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var connectionJob: Job? = null
    private var connectivityManager: ConnectivityManager? = null
    private var networkCallback: NetworkCallback? = null
    private val serviceStartedAt = Instant.now()
    private val configurationStore by lazy { ConfigurationStore(this) }
    private val agentLogBuffer by lazy { AgentLogBuffer(this) }
    private val taskStore by lazy { AgentTaskStore(this) }
    private val pendingLogAcknowledgements = ConcurrentHashMap<String, Set<String>>()
    private val taskStatusReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            val executionId = intent.getStringExtra(PackageInstallerStatusReceiver.EXTRA_EXECUTION_ID) ?: return
            serviceScope.launch { reportStoredTask(executionId) }
        }
    }

    @Volatile
    private var activeWebSocket: WebSocket? = null

    @Volatile
    private var activeCloseSignal: CompletableDeferred<Unit>? = null

    @Volatile
    private var activeProfile: AgentProfile? = null

    override fun onCreate() {
        super.onCreate()
        ContextCompat.registerReceiver(
            this,
            taskStatusReceiver,
            IntentFilter(ACTION_TASK_STATE_CHANGED),
            ContextCompat.RECEIVER_NOT_EXPORTED,
        )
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
        recordAgentLog("INFO", "connection", "SERVICE_STARTED", "Connection service started")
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
        unregisterReceiver(taskStatusReceiver)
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
            recordAgentLog(
                "INFO",
                "connection",
                "SESSION_RECONNECT_SCHEDULED",
                "Control-plane reconnect has been scheduled",
                details = JSONObject().put("attempt", attempt),
            )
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
                pendingLogAcknowledgements.clear()
                recordAgentLog("INFO", "connection", "SESSION_OPENED", "Connected to the control plane")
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
                    replayStoredTasks(webSocket, profile, closed)
                    flushLogs(webSocket, profile, closed)
                    while (closed.isActive) {
                        delay(LOG_UPLOAD_INTERVAL_MILLIS)
                        if (closed.isActive) flushLogs(webSocket, profile, closed)
                    }
                }
                serviceScope.launch {
                    while (closed.isActive) {
                        delay(configurationStore.heartbeatSeconds() * 1_000L)
                        if (!webSocket.send(envelope("session.heartbeat", JSONObject(), profile.deviceId))) {
                            closed.complete(Unit)
                        }
                    }
                }
                serviceScope.launch {
                    sendInventoryReport(webSocket, profile, includeApps = true, closed = closed)
                    while (closed.isActive) {
                        delay(configurationStore.inventoryIntervalHours() * 60L * 60L * 1_000L)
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
                    "session.ack" -> {
                        val acknowledged = pendingLogAcknowledgements.remove(message.optString("request_id"))
                        if (acknowledged != null) agentLogBuffer.acknowledge(acknowledged)
                    }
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
                    "config.apply" -> {
                        val requestId = message.optString("request_id")
                        if (requestId.isBlank()) return
                        val payload = message.optJSONObject("payload") ?: JSONObject()
                        serviceScope.launch {
                            applyConfiguration(webSocket, profile, requestId, payload, closed)
                        }
                    }
                    "task.dispatch" -> {
                        val requestId = message.optString("request_id")
                        if (requestId.isBlank()) return
                        val payload = message.optJSONObject("payload") ?: JSONObject()
                        serviceScope.launch {
                            receiveTaskDispatch(webSocket, profile, requestId, payload, closed)
                        }
                    }
                    "error" -> closed.complete(Unit)
                }
            }

            override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                closed.complete(Unit)
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                recordAgentLog(
                    "WARNING",
                    "connection",
                    "SESSION_TRANSPORT_FAILED",
                    "Control-plane transport failed",
                    details = JSONObject().put("exception_type", t.javaClass.simpleName),
                )
                closed.complete(Unit)
            }
        })
        activeWebSocket = websocket
        activeCloseSignal = closed
        activeProfile = profile
        try {
            closed.await()
        } finally {
            if (activeWebSocket === websocket) activeWebSocket = null
            if (activeCloseSignal === closed) {
                activeCloseSignal = null
                activeProfile = null
            }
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
        recordAgentLog(
            "INFO",
            "inventory",
            "INVENTORY_COLLECTION_STARTED",
            "Inventory collection started",
            requestId,
            JSONObject().put("include_apps", includeApps),
        )
        val report = runCatching { InventoryCollector(this, serviceStartedAt).collect(includeApps) }.getOrElse { error ->
            Log.e(TAG, "Inventory collection failed", error)
            recordAgentLog(
                "ERROR",
                "inventory",
                "INVENTORY_COLLECTION_FAILED",
                "Inventory collection failed",
                requestId,
                JSONObject().put("exception_type", error.javaClass.simpleName),
            )
            flushLogsWhenThresholdReached(webSocket, profile, closed)
            return
        }
        if (webSocket.send(envelope("inventory.report", report, profile.deviceId, requestId))) {
            recordAgentLog(
                "INFO",
                "inventory",
                "INVENTORY_REPORT_SENT",
                "Inventory report sent to the control plane",
                requestId,
                JSONObject().put("include_apps", includeApps),
            )
            flushLogsWhenThresholdReached(webSocket, profile, closed)
        } else {
            recordAgentLog("WARNING", "inventory", "INVENTORY_REPORT_SEND_FAILED", "Inventory report could not be sent", requestId)
            closed.complete(Unit)
        }
    }

    private fun applyConfiguration(
        webSocket: WebSocket,
        profile: AgentProfile,
        requestId: String,
        payload: JSONObject,
        closed: CompletableDeferred<Unit>,
    ) {
        val outcome = runCatching { configurationStore.apply(parseConfigApply(payload)) }
        outcome.onSuccess { applied ->
            val receipt = JSONObject().apply {
                put("config_id", applied.configuration.configId)
                put("version", applied.configuration.version)
                put("payload_sha256", applied.configuration.payloadSha256)
                put("applied_at", Instant.now().toString())
                if (applied.alreadyApplied) put("already_applied", true)
            }
            if (!webSocket.send(envelope("config.applied", receipt, profile.deviceId, requestId))) {
                recordAgentLog("WARNING", "configuration", "CONFIG_RECEIPT_SEND_FAILED", "Configuration receipt could not be sent", requestId)
                closed.complete(Unit)
                return
            }
            recordAgentLog(
                "INFO",
                "configuration",
                "CONFIG_APPLIED",
                "Configuration was applied",
                requestId,
                JSONObject().put("config_id", applied.configuration.configId).put("version", applied.configuration.version),
            )
            // Configuration changes are an inventory trigger in M1 so the PC
            // immediately sees the active Agent settings with the new receipt.
            if (closed.isActive) sendInventoryReport(webSocket, profile, includeApps = true, closed = closed)
        }.onFailure { error ->
            val failure = JSONObject().apply {
                put("config_id", payload.optString("config_id"))
                put("version", payload.optInt("version", -1))
                put("payload_sha256", payload.optString("payload_sha256"))
                put("error_code", (error as? ConfigApplyException)?.code ?: "INTERNAL_ERROR")
                put("error_message", error.message ?: "configuration could not be applied")
                put("failed_at", Instant.now().toString())
            }
            Log.w(TAG, "Configuration application failed", error)
            recordAgentLog(
                "WARNING",
                "configuration",
                "CONFIG_APPLY_FAILED",
                "Configuration application failed",
                requestId,
                JSONObject().put("error_code", (error as? ConfigApplyException)?.code ?: "INTERNAL_ERROR"),
            )
            if (!webSocket.send(envelope("config.apply.failed", failure, profile.deviceId, requestId))) {
                closed.complete(Unit)
            }
            flushLogsWhenThresholdReached(webSocket, profile, closed)
        }
    }

    private fun receiveTaskDispatch(
        webSocket: WebSocket,
        profile: AgentProfile,
        requestId: String,
        payload: JSONObject,
        closed: CompletableDeferred<Unit>,
    ) {
        val dispatch = runCatching { parseAppUninstallDispatch(payload) }.getOrElse { error ->
            recordAgentLog(
                "WARNING",
                "task",
                "TASK_DISPATCH_REJECTED",
                "Task dispatch was rejected",
                requestId,
                JSONObject().put("exception_type", error.javaClass.simpleName),
            )
            flushLogsWhenThresholdReached(webSocket, profile, closed)
            return
        }
        val existing = taskStore.findByIdempotencyKey(dispatch.idempotencyKey)
        if (existing != null) {
            if (existing.taskId != dispatch.taskId || existing.executionId != dispatch.executionId) {
                recordAgentLog(
                    "WARNING",
                    "task",
                    "TASK_IDEMPOTENCY_CONFLICT",
                    "Task dispatch idempotency key conflicts with an existing execution",
                    requestId,
                )
                return
            }
            sendTaskRecord(webSocket, profile, existing, closed)
            return
        }

        val accepted = taskStore.create(dispatch, requestId)
        sendTaskAccepted(webSocket, profile, accepted, closed)
        if (accepted.packageName == packageName) {
            val failed = taskStore.complete(
                accepted.executionId,
                "failed",
                "AGENT_SELF_UNINSTALL_FORBIDDEN",
                "The Agent cannot uninstall itself because it must report the task result",
                JSONObject().put("package_name", accepted.packageName).put("phase", "validation"),
            ) ?: return
            sendTaskCompleted(webSocket, profile, failed, closed)
            return
        }
        val running = taskStore.updateStatus(dispatch.executionId, "running") ?: return
        sendTaskProgress(webSocket, profile, running, "已请求 Android 系统卸载", closed)
        try {
            requestSystemUninstall(running)
            recordAgentLog(
                "INFO",
                "task",
                "PACKAGE_UNINSTALL_REQUESTED",
                "Android package installer uninstall request created",
                running.requestId,
                JSONObject().put("task_id", running.taskId).put("package_name", running.packageName),
            )
        } catch (error: Exception) {
            val failed = taskStore.complete(
                running.executionId,
                "failed",
                "PACKAGE_UNINSTALL_FAILED",
                "Could not request Android uninstall: ${error.javaClass.simpleName}",
                JSONObject().put("package_name", running.packageName).put("phase", "request"),
            ) ?: return
            sendTaskCompleted(webSocket, profile, failed, closed)
        }
    }

    private fun requestSystemUninstall(record: AgentTaskRecord) {
        val callback = Intent(this, PackageInstallerStatusReceiver::class.java)
            .putExtra(PackageInstallerStatusReceiver.EXTRA_EXECUTION_ID, record.executionId)
        val flags = PendingIntent.FLAG_UPDATE_CURRENT or (if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0)
        val statusReceiver = PendingIntent.getBroadcast(this, record.executionId.hashCode(), callback, flags)
        packageManager.packageInstaller.uninstall(record.packageName, statusReceiver.intentSender)
    }

    private fun replayStoredTasks(webSocket: WebSocket, profile: AgentProfile, closed: CompletableDeferred<Unit>) {
        taskStore.records().forEach { record -> sendTaskRecord(webSocket, profile, record, closed) }
    }

    private fun reportStoredTask(executionId: String) {
        val webSocket = activeWebSocket ?: return
        val profile = activeProfile ?: return
        val closed = activeCloseSignal ?: return
        taskStore.findByExecutionId(executionId)?.let { record -> sendTaskRecord(webSocket, profile, record, closed) }
    }

    private fun sendTaskRecord(webSocket: WebSocket, profile: AgentProfile, record: AgentTaskRecord, closed: CompletableDeferred<Unit>) {
        if (!sendTaskAccepted(webSocket, profile, record, closed)) return
        when (record.status) {
            "running", "awaiting_user_confirmation" -> sendTaskProgress(webSocket, profile, record, null, closed)
            "succeeded", "failed", "cancelled" -> sendTaskCompleted(webSocket, profile, record, closed)
        }
    }

    private fun sendTaskAccepted(webSocket: WebSocket, profile: AgentProfile, record: AgentTaskRecord, closed: CompletableDeferred<Unit>): Boolean =
        sendTaskEnvelope(
            webSocket,
            profile,
            "task.accepted",
            JSONObject().apply {
                put("task_id", record.taskId)
                put("execution_id", record.executionId)
                put("idempotency_key", record.idempotencyKey)
                put("accepted_at", record.acceptedAt)
            },
            record.requestId,
            closed,
        )

    private fun sendTaskProgress(
        webSocket: WebSocket,
        profile: AgentProfile,
        record: AgentTaskRecord,
        message: String?,
        closed: CompletableDeferred<Unit>,
    ): Boolean = sendTaskEnvelope(
        webSocket,
        profile,
        "task.progress",
        JSONObject().apply {
            put("task_id", record.taskId)
            put("execution_id", record.executionId)
            put("state", record.status)
            put("occurred_at", record.updatedAt)
            if (message != null) put("message", message)
        },
        record.requestId,
        closed,
    )

    private fun sendTaskCompleted(webSocket: WebSocket, profile: AgentProfile, record: AgentTaskRecord, closed: CompletableDeferred<Unit>): Boolean {
        val payload = JSONObject().apply {
            put("task_id", record.taskId)
            put("execution_id", record.executionId)
            put("status", record.status)
            put("completed_at", record.completedAt ?: record.updatedAt)
            if (record.status != "succeeded") {
                put("error_code", record.errorCode ?: "PACKAGE_UNINSTALL_FAILED")
                put("error_message", record.errorMessage ?: "Android package operation failed")
            }
            put("result", record.result)
        }
        return sendTaskEnvelope(webSocket, profile, "task.completed", payload, record.requestId, closed)
    }

    private fun sendTaskEnvelope(
        webSocket: WebSocket,
        profile: AgentProfile,
        type: String,
        payload: JSONObject,
        requestId: String,
        closed: CompletableDeferred<Unit>,
    ): Boolean {
        if (webSocket.send(envelope(type, payload, profile.deviceId, requestId))) return true
        closed.complete(Unit)
        return false
    }

    private fun recordAgentLog(
        level: String,
        component: String,
        eventCode: String,
        message: String,
        requestId: String = UUID.randomUUID().toString(),
        details: JSONObject = JSONObject(),
    ) {
        val thresholdReached = agentLogBuffer.append(level, component, eventCode, message, configurationStore.logLevel(), requestId, details)
        if (thresholdReached) {
            val webSocket = activeWebSocket
            val profile = activeProfile
            val closed = activeCloseSignal
            if (webSocket != null && profile != null && closed != null && closed.isActive) {
                serviceScope.launch { flushLogs(webSocket, profile, closed) }
            }
        }
    }

    private fun flushLogsWhenThresholdReached(webSocket: WebSocket, profile: AgentProfile, closed: CompletableDeferred<Unit>) {
        if (agentLogBuffer.pendingByteCount() >= LOG_UPLOAD_THRESHOLD_BYTES) flushLogs(webSocket, profile, closed)
    }

    private fun flushLogs(webSocket: WebSocket, profile: AgentProfile, closed: CompletableDeferred<Unit>) {
        val batch = agentLogBuffer.nextBatch() ?: return
        val requestId = UUID.randomUUID().toString()
        pendingLogAcknowledgements[requestId] = batch.eventIds
        if (!webSocket.send(envelope("log.batch", JSONObject().put("entries", batch.entries), profile.deviceId, requestId))) {
            pendingLogAcknowledgements.remove(requestId)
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
        private const val LOG_UPLOAD_INTERVAL_MILLIS = 5_000L
        private const val LOG_UPLOAD_THRESHOLD_BYTES = 64 * 1024
        const val ACTION_TASK_STATE_CHANGED = "com.ahrc.agent.TASK_STATE_CHANGED"

        fun start(context: Context) {
            val intent = Intent(context, ConnectionService::class.java)
            if (Build.VERSION.SDK_INT >= 26) context.startForegroundService(intent) else context.startService(intent)
        }
    }
}
