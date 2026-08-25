package com.ahrc.agent

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.content.pm.PackageManager
import android.os.Build
import android.util.Log
import kotlin.concurrent.thread

/** Receives the official PackageInstaller result for one interactive package operation. */
class PackageInstallerStatusReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val pendingResult = goAsync()
        thread(name = "ahrc-package-result") {
            try {
                handleResult(context.applicationContext, intent)
            } catch (error: Exception) {
                Log.w(TAG, "Could not process package-installer result", error)
            } finally {
                pendingResult.finish()
            }
        }
    }

    private fun handleResult(context: Context, intent: Intent) {
        val executionId = intent.getStringExtra(EXTRA_EXECUTION_ID) ?: return
        val store = AgentTaskStore(context)
        val record = store.findByExecutionId(executionId) ?: return
        val status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)
        val systemMessage = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE)?.take(1_024)
        when (status) {
            PackageInstaller.STATUS_PENDING_USER_ACTION -> {
                store.updateStatus(executionId, "awaiting_user_confirmation")
                val confirmation = pendingUserAction(intent)
                if (confirmation == null) {
                    store.complete(
                        executionId,
                        "failed",
                        failureCode(record),
                        "Android did not provide a ${operationName(record)} confirmation activity",
                        result(record.packageName, status, systemMessage),
                    )
                } else {
                    runCatching {
                        confirmation.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                        context.startActivity(confirmation)
                    }.onFailure { error ->
                        store.complete(
                            executionId,
                            "failed",
                            "CAPABILITY_UNAVAILABLE",
                            "Could not show Android's ${operationName(record)} confirmation: ${error.javaClass.simpleName}",
                            result(record.packageName, status, systemMessage),
                        )
                    }
                }
            }
            PackageInstaller.STATUS_SUCCESS -> {
                if (record.kind == "app.install") {
                    val verification = verifyInstalledVersion(context.packageManager, record)
                    if (verification == null) {
                        store.complete(
                            executionId,
                            "succeeded",
                            result = result(record.packageName, status, systemMessage).put("verified_installed_version", true),
                        )
                    } else {
                        store.complete(
                            executionId,
                            "failed",
                            "PACKAGE_INSTALL_VERIFICATION_FAILED",
                            verification,
                            result(record.packageName, status, systemMessage).put("verified_installed_version", false),
                        )
                    }
                } else if (isPackageInstalled(context.packageManager, record.packageName)) {
                    store.complete(
                        executionId,
                        "failed",
                        "PACKAGE_UNINSTALL_VERIFICATION_FAILED",
                        "Android reported success but the package is still installed",
                        result(record.packageName, status, systemMessage).put("verified_not_installed", false),
                    )
                } else {
                    store.complete(
                        executionId,
                        "succeeded",
                        result = result(record.packageName, status, systemMessage).put("verified_not_installed", true),
                    )
                }
            }
            PackageInstaller.STATUS_FAILURE_ABORTED -> store.complete(
                executionId,
                "cancelled",
                "USER_CANCELLED",
                systemMessage ?: "The Android ${operationName(record)} confirmation was cancelled",
                result(record.packageName, status, systemMessage),
            )
            else -> store.complete(
                executionId,
                "failed",
                failureCode(record),
                systemMessage ?: "Android package installer returned status $status",
                result(record.packageName, status, systemMessage),
            )
        }
        context.sendBroadcast(
            Intent(ConnectionService.ACTION_TASK_STATE_CHANGED)
                .setPackage(context.packageName)
                .putExtra(EXTRA_EXECUTION_ID, executionId),
        )
    }

    @Suppress("DEPRECATION")
    private fun pendingUserAction(intent: Intent): Intent? = if (Build.VERSION.SDK_INT >= 33) {
        intent.getParcelableExtra(Intent.EXTRA_INTENT, Intent::class.java)
    } else {
        intent.getParcelableExtra(Intent.EXTRA_INTENT)
    }

    @Suppress("DEPRECATION")
    private fun isPackageInstalled(packageManager: PackageManager, packageName: String): Boolean = try {
        if (Build.VERSION.SDK_INT >= 33) {
            packageManager.getPackageInfo(packageName, PackageManager.PackageInfoFlags.of(0L))
        } else {
            packageManager.getPackageInfo(packageName, 0)
        }
        true
    } catch (_: PackageManager.NameNotFoundException) {
        false
    }

    @Suppress("DEPRECATION")
    private fun verifyInstalledVersion(packageManager: PackageManager, record: AgentTaskRecord): String? = try {
        val info = if (Build.VERSION.SDK_INT >= 33) {
            packageManager.getPackageInfo(record.packageName, PackageManager.PackageInfoFlags.of(0L))
        } else {
            packageManager.getPackageInfo(record.packageName, 0)
        }
        when {
            info.versionName != record.versionName -> "Android reported success but versionName does not match the expected APK"
            info.longVersionCode != record.versionCode -> "Android reported success but versionCode does not match the expected APK"
            else -> null
        }
    } catch (_: PackageManager.NameNotFoundException) {
        "Android reported success but the installed package was not found"
    }

    private fun operationName(record: AgentTaskRecord): String = if (record.kind == "app.install") "install" else "uninstall"

    private fun failureCode(record: AgentTaskRecord): String = if (record.kind == "app.install") "PACKAGE_INSTALL_FAILED" else "PACKAGE_UNINSTALL_FAILED"

    private fun result(packageName: String, status: Int, systemMessage: String?) = org.json.JSONObject().apply {
        put("package_name", packageName)
        put("package_installer_status", status)
        if (systemMessage != null) put("package_installer_message", systemMessage)
    }

    companion object {
        const val EXTRA_EXECUTION_ID = "com.ahrc.agent.extra.EXECUTION_ID"
        private const val TAG = "AhrcPackageResult"
    }
}
