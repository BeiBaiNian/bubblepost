package com.bubblepost.pet

import java.net.InetSocketAddress
import java.net.Proxy
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class LocalPoliciesTest {
    @Test
    fun emptyCredentialsAreMissing() {
        val result = loadStoredConnection(null, null, null, null, null) { _, _ -> error("Unexpected decryption") }
        assertEquals(CredentialLoadResult.Missing, result)
    }

    @Test
    fun partialCredentialsAndInvalidPortsAreRejectedBeforeDecryption() {
        val decrypt: (String, String) -> String = { _, _ -> error("Unexpected decryption") }
        assertEquals(CredentialLoadResult.Invalid, loadStoredConnection(null, null, 443, null, null, decrypt))
        assertEquals(CredentialLoadResult.Invalid, loadStoredConnection("https", "example.org", 443, "cipher", null, decrypt))
        for (port in listOf(null, 0, 65536)) {
            assertEquals(CredentialLoadResult.Invalid, loadStoredConnection("https", "example.org", port, "cipher", "iv", decrypt))
        }
    }

    @Test
    fun httpsDoesNotInspectProxySettings() {
        assertFalse(hasHttpProxy("https", { error("Device settings queried") },
            { error("System properties queried") }, { error("Proxy selector queried") }))
    }

    @Test
    fun httpRejectsEveryProxySignalAndLookupFailure() {
        val direct = listOf(Proxy.NO_PROXY)
        val http = Proxy(Proxy.Type.HTTP, InetSocketAddress.createUnresolved("proxy.example", 8080))
        assertTrue(hasHttpProxy("http", { "proxy.example" to null }, { null }, { direct }))
        assertTrue(hasHttpProxy("http", { null to "https://example.org/proxy.pac" }, { null }, { direct }))
        assertTrue(hasHttpProxy("http", { null to null }, { "proxy.example" }, { direct }))
        assertTrue(hasHttpProxy("http", { null to null }, { null }, { direct + http }))
        assertTrue(hasHttpProxy("http", { null to null }, { null }, { error("Proxy selector failed") }))
        assertFalse(hasHttpProxy("http", { null to "" }, { null }, { direct }))
    }

    @Test
    fun supportedImagesWithValidSizeAreAllowed() {
        assertTrue(ImageUploadPolicy.allowsType("image/png", "image"))
        assertTrue(ImageUploadPolicy.allowsType("application/octet-stream", "image.JPEG"))
        assertTrue(ImageUploadPolicy.allowsType(null, "image.webp"))
        assertTrue(ImageUploadPolicy.allowsSize(1))
    }

    @Test
    fun unknownMimeTypesAndUnsupportedExtensionsAreRejected() {
        assertFalse(ImageUploadPolicy.allowsType("application/pdf", "image.png"))
        assertFalse(ImageUploadPolicy.allowsType("application/octet-stream", "image.pdf"))
        assertFalse(ImageUploadPolicy.allowsType(null, "image"))
    }

    @Test
    fun imageSizeLimitIncludesTheBoundary() {
        assertFalse(ImageUploadPolicy.allowsSize(0))
        assertFalse(ImageUploadPolicy.allowsSize(ImageUploadPolicy.MAX_BYTES + 1))
        assertTrue(ImageUploadPolicy.allowsSize(ImageUploadPolicy.MAX_BYTES))
    }
}
