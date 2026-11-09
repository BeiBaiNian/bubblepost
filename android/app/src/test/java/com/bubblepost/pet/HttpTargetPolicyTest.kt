package com.bubblepost.pet

import org.junit.Assert.assertTrue
import org.junit.Test

class HttpTargetPolicyTest {
    @Test
    fun `HTTP accepts private and public numeric IP literals`() {
        listOf(
            "127.0.0.1",
            "10.0.2.2",
            "192.168.1.25",
            "169.254.1.1",
            "8.8.8.8",
            "100.64.0.1",
            "2001:4860:4860::8888",
            "::1",
            "fe80::1",
            "fd00::25",
        ).forEach { address ->
            HttpTargetPolicy.requireDirectTarget(ConnectionConfig("http", address, 5800, "x"))
        }
    }

    @Test
    fun `HTTP rejects unspecified and multicast addresses`() {
        listOf("0.0.0.0", "224.0.0.1", "::", "ff02::1").forEach { address ->
            var rejected = false
            try {
                HttpTargetPolicy.requireDirectTarget(ConnectionConfig("http", address, 5800, "x"))
            } catch (_: NonDirectHttpTargetException) {
                rejected = true
            }
            assertTrue(address, rejected)
        }
    }

    @Test
    fun `HTTP rejects domains`() {
        var rejected = false
        try {
            HttpTargetPolicy.requireDirectTarget(ConnectionConfig("http", "example.com", 5800, "x"))
        } catch (_: NonDirectHttpTargetException) {
            rejected = true
        }
        assertTrue(rejected)
    }

    @Test
    fun `HTTPS allows domains without HTTP target checks`() {
        HttpTargetPolicy.requireDirectTarget(ConnectionConfig("https", "example.com", 443, "x"))
    }
}
