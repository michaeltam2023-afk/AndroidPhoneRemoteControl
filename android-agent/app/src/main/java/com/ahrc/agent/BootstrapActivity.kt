package com.ahrc.agent

import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.view.View
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.lifecycle.lifecycleScope
import kotlinx.coroutines.launch

class BootstrapActivity : AppCompatActivity() {
    private lateinit var status: TextView
    private lateinit var pairingPayload: EditText
    private val notificationPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { refreshStatus() }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(content())
        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            notificationPermission.launch(android.Manifest.permission.POST_NOTIFICATIONS)
        }
        if (SecureSessionStore(this).load() != null) ConnectionService.start(this)
        refreshStatus()
    }

    override fun onResume() {
        super.onResume()
        refreshStatus()
    }

    private fun content(): View = ScrollView(this).apply {
        addView(LinearLayout(this@BootstrapActivity).apply {
            orientation = LinearLayout.VERTICAL
            val padding = (24 * resources.displayMetrics.density).toInt()
            setPadding(padding, padding, padding, padding)
            addView(TextView(this@BootstrapActivity).apply {
                text = "AHRC Android Agent\n\n请扫描控制端的二维码；当前 P0 版本也支持粘贴二维码 JSON 载荷以完成链路验证。"
                textSize = 18f
            })
            pairingPayload = EditText(this@BootstrapActivity).apply {
                hint = "粘贴配对二维码 JSON"
                minLines = 6
            }
            addView(pairingPayload)
            addView(Button(this@BootstrapActivity).apply {
                text = "请求配对"
                setOnClickListener { beginPairing() }
            })
            addView(Button(this@BootstrapActivity).apply {
                text = "打开无障碍设置"
                setOnClickListener { startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)) }
            })
            status = TextView(this@BootstrapActivity).apply { textSize = 14f }
            addView(status)
        })
    }

    private fun beginPairing() {
        lifecycleScope.launch {
            status.text = "正在验证控制端证书并提交配对请求…"
            runCatching { PairingPayload.parse(pairingPayload.text.toString()) }
                .onFailure { status.text = "配对载荷无效：${it.message}" }
                .onSuccess { payload ->
                    runCatching { PairingClient(this@BootstrapActivity, DeviceIdentity(this@BootstrapActivity)).requestApproval(payload) }
                        .onFailure { status.text = "配对失败：${it.message}" }
                        .onSuccess { profile ->
                            SecureSessionStore(this@BootstrapActivity).save(profile)
                            ConnectionService.start(this@BootstrapActivity)
                            status.text = "已配对；连接服务已启动。"
                            refreshStatus()
                        }
                }
        }
    }

    private fun refreshStatus() {
        val session = SecureSessionStore(this).load()
        status.text = buildString {
            append(if (session == null) "状态：未配对" else "状态：已配对（${session.deviceId}）")
            append("\n\n").append(CapabilityDiagnostics(this@BootstrapActivity).summary())
        }
    }
}
