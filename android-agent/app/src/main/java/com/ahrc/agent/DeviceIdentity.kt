package com.ahrc.agent

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import java.security.KeyPairGenerator
import java.security.KeyStore

/** A non-exportable Keystore key establishes the device's stable local identity. */
class DeviceIdentity(private val context: Context) {
    private val alias = "ahrc_device_identity"

    fun publicKeyPem(): String {
        val keyStore = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        if (!keyStore.containsAlias(alias)) {
            KeyPairGenerator.getInstance(KeyProperties.KEY_ALGORITHM_EC, "AndroidKeyStore").apply {
                initialize(
                    KeyGenParameterSpec.Builder(alias, KeyProperties.PURPOSE_SIGN or KeyProperties.PURPOSE_VERIFY)
                        .setDigests(KeyProperties.DIGEST_SHA256)
                        .build(),
                )
                generateKeyPair()
            }
        }
        val encoded = keyStore.getCertificate(alias).publicKey.encoded
        return "-----BEGIN PUBLIC KEY-----\n${Base64.encodeToString(encoded, Base64.NO_WRAP)}\n-----END PUBLIC KEY-----"
    }
}
