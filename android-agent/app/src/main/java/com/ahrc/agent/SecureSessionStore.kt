package com.ahrc.agent

import android.content.Context
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey

/** Stores only the post-approval credential; encryption is backed by Android Keystore. */
class SecureSessionStore(context: Context) {
    private val preferences = EncryptedSharedPreferences.create(
        context,
        "ahrc-agent-session",
        MasterKey.Builder(context).setKeyScheme(MasterKey.KeyScheme.AES256_GCM).build(),
        EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
        EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
    )

    fun save(profile: AgentProfile) {
        preferences.edit()
            .putString("control_plane_url", profile.controlPlaneUrl)
            .putString("certificate_fingerprint", profile.certificateFingerprint)
            .putString("device_id", profile.deviceId)
            .putString("device_credential", profile.deviceCredential)
            .apply()
    }

    fun load(): AgentProfile? {
        val url = preferences.getString("control_plane_url", null) ?: return null
        val fingerprint = preferences.getString("certificate_fingerprint", null) ?: return null
        val deviceId = preferences.getString("device_id", null) ?: return null
        val credential = preferences.getString("device_credential", null) ?: return null
        return AgentProfile(url, fingerprint, deviceId, credential)
    }

    fun clear() = preferences.edit().clear().apply()
}
