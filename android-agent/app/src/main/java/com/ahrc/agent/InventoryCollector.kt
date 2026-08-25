package com.ahrc.agent

import android.app.ActivityManager
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.ApplicationInfo
import android.os.BatteryManager
import android.os.Build
import android.os.Environment
import android.os.StatFs
import org.json.JSONArray
import org.json.JSONObject
import java.net.InetAddress
import java.net.NetworkInterface
import java.time.Instant
import java.time.ZoneId
import java.util.Collections
import java.util.Locale

/** Collects the P2-A snapshot without requiring root, ADB, or hidden APIs. */
class InventoryCollector(
    private val context: Context,
    private val serviceStartedAt: Instant,
) {
    fun collect(includeApps: Boolean): JSONObject {
        val applicationCollection = collectApplications(includeApps)
        val report = report(applicationCollection)
        // Application labels can make an otherwise valid 2,000-package list
        // exceed the WSS protocol's 256 KiB envelope limit. A partial list
        // would incorrectly mark omitted packages as uninstalled on the PC,
        // so explicitly omit the full list instead.
        return if (applicationCollection.included && report.toString().toByteArray(Charsets.UTF_8).size > MAX_REPORT_PAYLOAD_BYTES) {
            report(ApplicationCollection(false, JSONArray(), "report_too_large"))
        } else {
            report
        }
    }

    private fun report(applicationCollection: ApplicationCollection): JSONObject = JSONObject().apply {
            put("collected_at", Instant.now().toString())
            put("hardware", collectHardware())
            put("system", collectSystem())
            put("network", collectNetwork())
            put("agent", collectAgent())
            put("applications_included", applicationCollection.included)
            put("applications", applicationCollection.applications)
            applicationCollection.unavailableReason?.let { put("applications_unavailable_reason", it) }
    }

    private fun collectHardware(): JSONObject {
        val memory = ActivityManager.MemoryInfo().also {
            (context.getSystemService(Context.ACTIVITY_SERVICE) as ActivityManager).getMemoryInfo(it)
        }
        val dataDirectory = StatFs(Environment.getDataDirectory().absolutePath)
        val battery = context.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        val level = battery?.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) ?: -1
        val scale = battery?.getIntExtra(BatteryManager.EXTRA_SCALE, -1) ?: -1
        val batteryStatus = battery?.getIntExtra(BatteryManager.EXTRA_STATUS, -1) ?: -1
        return JSONObject().apply {
            put("brand", Build.BRAND)
            put("manufacturer", Build.MANUFACTURER)
            put("model", Build.MODEL)
            put("device_code", Build.DEVICE)
            put("cpu_abis", JSONArray(Build.SUPPORTED_ABIS.toList()))
            put("cpu_core_count", Runtime.getRuntime().availableProcessors())
            put("total_memory_bytes", memory.totalMem)
            put("storage_total_bytes", dataDirectory.totalBytes)
            put("storage_available_bytes", dataDirectory.availableBytes)
            putNullableWithReason(
                "battery_level_percent", if (level >= 0 && scale > 0) level * 100 / scale else null, "battery_status_unavailable",
            )
            putNullableWithReason(
                "is_charging",
                when (batteryStatus) {
                    BatteryManager.BATTERY_STATUS_CHARGING, BatteryManager.BATTERY_STATUS_FULL -> true
                    BatteryManager.BATTERY_STATUS_DISCHARGING, BatteryManager.BATTERY_STATUS_NOT_CHARGING -> false
                    else -> null
                },
                "battery_status_unavailable",
            )
        }
    }

    private fun collectSystem(): JSONObject = JSONObject().apply {
        put("android_version", Build.VERSION.RELEASE)
        put("api_level", Build.VERSION.SDK_INT)
        putNullableWithReason("security_patch", Build.VERSION.SECURITY_PATCH.takeIf { it.isNotBlank() }, "security_patch_unavailable")
        put("build_display", Build.DISPLAY)
        put("build_incremental", Build.VERSION.INCREMENTAL)
        put("timezone", ZoneId.systemDefault().id)
        put("language", Locale.getDefault().toLanguageTag())
    }

    private fun collectNetwork(): JSONObject = JSONObject().apply {
        putNullableWithReason("local_ip", localIpAddress(), "no_non_loopback_address")
        putNullable("wifi_ssid", null)
        put("wifi_ssid_unavailable_reason", "location_permission_not_granted")
        putNullableWithReason("signal_level", null, "not_collected_in_p2_a")
        put("connection_type", activeConnectionType())
    }

    private fun collectAgent(): JSONObject {
        val packageInfo = context.packageManager.getPackageInfo(context.packageName, 0)
        val diagnostics = CapabilityDiagnostics(context)
        return JSONObject().apply {
            put("package_name", context.packageName)
            put("version_name", packageInfo.versionName ?: AGENT_VERSION)
            put("version_code", packageInfo.longVersionCode)
            put("protocol_version", PROTOCOL_VERSION)
            put("last_started_at", serviceStartedAt.toString())
            put("capabilities", JSONArray(diagnostics.availableCapabilities()))
            put(
                "permission_status",
                JSONObject().apply {
                    put("accessibility", diagnostics.isAccessibilityEnabled())
                    put("notifications", diagnostics.hasNotificationPermission())
                    put("unknown_sources_install", diagnostics.canRequestPackageInstalls())
                    put("battery_optimization_ignored", diagnostics.isIgnoringBatteryOptimizations())
                },
            )
        }
    }

    private fun collectApplications(includeApps: Boolean): ApplicationCollection {
        if (!includeApps) return ApplicationCollection(false, JSONArray(), "not_requested")
        return runCatching {
            val installedPackages = context.packageManager.getInstalledPackages(0)
            if (installedPackages.size > MAX_APPLICATIONS) {
                return@runCatching ApplicationCollection(false, JSONArray(), "too_many_packages:${installedPackages.size}")
            }
            val applications = installedPackages.sortedBy { it.packageName }
            val result = JSONArray()
            applications.forEach { packageInfo ->
                val applicationInfo = packageInfo.applicationInfo
                val unavailableFields = buildList {
                    if (applicationInfo == null) add("application_info")
                    if (packageInfo.versionName == null) add("version_name")
                }
                result.put(JSONObject().apply {
                    put("package_name", packageInfo.packageName)
                    putNullable("app_name", applicationInfo?.let { context.packageManager.getApplicationLabel(it).toString() })
                    putNullable("version_name", packageInfo.versionName)
                    put("version_code", packageInfo.longVersionCode)
                    putNullable(
                        "is_system_app",
                        applicationInfo?.let { info -> (info.flags and ApplicationInfo.FLAG_SYSTEM) != 0 },
                    )
                    put("first_install_at", Instant.ofEpochMilli(packageInfo.firstInstallTime).toString())
                    put("last_update_at", Instant.ofEpochMilli(packageInfo.lastUpdateTime).toString())
                    if (unavailableFields.isNotEmpty()) put("unavailable_reason", unavailableFields.joinToString(",") + "_unavailable")
                })
            }
            ApplicationCollection(true, result, null)
        }.getOrElse { error ->
            ApplicationCollection(false, JSONArray(), "package_manager_unavailable:${error.javaClass.simpleName}")
        }
    }

    private fun localIpAddress(): String? = runCatching {
        Collections.list(NetworkInterface.getNetworkInterfaces())
            .asSequence()
            .filter { it.isUp && !it.isLoopback }
            .flatMap { Collections.list(it.inetAddresses).asSequence() }
            .firstOrNull { address -> address is InetAddress && !address.isLoopbackAddress && !address.isLinkLocalAddress }
            ?.hostAddress
    }.getOrNull()

    private fun activeConnectionType(): String = runCatching {
        val manager = context.getSystemService(Context.CONNECTIVITY_SERVICE) as android.net.ConnectivityManager
        val capabilities = manager.getNetworkCapabilities(manager.activeNetwork) ?: return@runCatching "none"
        when {
            capabilities.hasTransport(android.net.NetworkCapabilities.TRANSPORT_WIFI) -> "wifi"
            capabilities.hasTransport(android.net.NetworkCapabilities.TRANSPORT_CELLULAR) -> "cellular"
            capabilities.hasTransport(android.net.NetworkCapabilities.TRANSPORT_ETHERNET) -> "ethernet"
            else -> "other"
        }
    }.getOrDefault("unavailable")

    private fun JSONObject.putNullable(name: String, value: Any?) {
        put(name, value ?: JSONObject.NULL)
    }

    private fun JSONObject.putNullableWithReason(name: String, value: Any?, unavailableReason: String) {
        putNullable(name, value)
        if (value == null) put("${name}_unavailable_reason", unavailableReason)
    }

    private data class ApplicationCollection(
        val included: Boolean,
        val applications: JSONArray,
        val unavailableReason: String?,
    )

    private companion object {
        const val MAX_APPLICATIONS = 2_000
        const val MAX_REPORT_PAYLOAD_BYTES = 255 * 1024
    }
}
