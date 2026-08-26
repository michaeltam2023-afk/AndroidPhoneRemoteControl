package com.ahrc.agent

import org.junit.Assert.assertEquals
import org.junit.Test
import java.security.MessageDigest

class ApkCertificateDigestsTest {
    @Test
    fun `uses modern signing certificates when they are available`() {
        val modern = "modern certificate".encodeToByteArray()
        val legacy = "legacy certificate".encodeToByteArray()

        assertEquals(listOf(digest(modern)), ApkCertificateDigests.resolve(listOf(modern), listOf(legacy)))
    }

    @Test
    fun `falls back to legacy signatures when a vendor omits signingInfo for an archive`() {
        val legacy = "legacy certificate".encodeToByteArray()

        assertEquals(listOf(digest(legacy)), ApkCertificateDigests.resolve(emptyList(), listOf(legacy)))
    }

    @Test
    fun `deduplicates and sorts certificate digests`() {
        val first = "first certificate".encodeToByteArray()
        val second = "second certificate".encodeToByteArray()

        assertEquals(
            listOf(digest(first), digest(second)).sorted(),
            ApkCertificateDigests.resolve(listOf(second, first, second), emptyList()),
        )
    }

    private fun digest(certificate: ByteArray): String =
        MessageDigest.getInstance("SHA-256").digest(certificate).joinToString("") { "%02x".format(it.toInt() and 0xff) }
}
