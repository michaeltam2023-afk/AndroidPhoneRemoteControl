package com.ahrc.agent

import java.security.MessageDigest
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import javax.net.ssl.TrustManager
import javax.net.ssl.TrustManagerFactory
import javax.net.ssl.X509TrustManager
import javax.net.ssl.SSLContext

/** Trusts exactly the DER SHA-256 fingerprint embedded in the pairing QR code. */
class PinnedLeafTrustManager(private val expectedFingerprint: String) : X509TrustManager {
    override fun checkClientTrusted(chain: Array<X509Certificate>, authType: String) = Unit

    override fun checkServerTrusted(chain: Array<X509Certificate>, authType: String) {
        val leaf = chain.firstOrNull() ?: throw CertificateException("服务器未提供证书")
        leaf.checkValidity()
        val actual = MessageDigest.getInstance("SHA-256").digest(leaf.encoded).joinToString("") { "%02x".format(it) }
        if (!actual.equals(expectedFingerprint, ignoreCase = true)) {
            throw CertificateException("控制端证书指纹不匹配")
        }
    }

    override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
}

fun pinnedSslContext(fingerprint: String): Pair<SSLContext, X509TrustManager> {
    val trustManager = PinnedLeafTrustManager(fingerprint)
    return SSLContext.getInstance("TLS").apply { init(null, arrayOf<TrustManager>(trustManager), null) } to trustManager
}
