package com.ahrc.agent

import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import android.os.PowerManager
import android.provider.Settings

class CapabilityDiagnostics(private val context: Context) {
    fun availableCapabilities(): List<String> = buildList {
        if (isAccessibilityEnabled()) add("accessibility")
        if (hasNotificationPermission()) add("notifications")
        if (context.packageManager.canRequestPackageInstalls()) add("unknown_sources_install")
        if (isIgnoringBatteryOptimizations()) add("battery_optimization_ignored")
    }

    fun summary(): String = buildString {
        append("无障碍：").append(if (isAccessibilityEnabled()) "已授权" else "未授权")
        append("\n通知：").append(if (hasNotificationPermission()) "已授权" else "未授权")
        append("\n未知来源安装：").append(if (context.packageManager.canRequestPackageInstalls()) "已授权" else "未授权")
        append("\n电池优化：").append(if (isIgnoringBatteryOptimizations()) "已忽略" else "未忽略")
    }

    fun isAccessibilityEnabled(): Boolean {
        val enabled = Settings.Secure.getString(context.contentResolver, Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES) ?: return false
        return enabled.split(':').any { it.startsWith(context.packageName, ignoreCase = true) }
    }

    fun hasNotificationPermission(): Boolean =
        Build.VERSION.SDK_INT < 33 || context.checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED

    fun isIgnoringBatteryOptimizations(): Boolean =
        (context.getSystemService(Context.POWER_SERVICE) as PowerManager).isIgnoringBatteryOptimizations(context.packageName)

    fun canRequestPackageInstalls(): Boolean = context.packageManager.canRequestPackageInstalls()
}
