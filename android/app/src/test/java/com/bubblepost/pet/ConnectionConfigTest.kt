package com.bubblepost.pet

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ConnectionConfigTest {
    @Test
    fun `builds overview URL and encodes token delimiters separately`() {
        val result = ConnectionConfig.parse("http", "192.168.1.25", "5800", "a+b&c=d")
        val config = result.config!!
        assertEquals("http://192.168.1.25:5800", config.origin)
        assertEquals("http://192.168.1.25:5800/?token=a%2Bb%26c%3Dd", config.overviewUrl)
    }

    @Test
    fun `normalizes domains and wraps IPv6 literals`() {
        val domain = ConnectionConfig.parse("HTTPS", "Example.COM.", "443", "x").config!!
        assertEquals("example.com", domain.host)
        assertEquals("https://example.com:443/?token=x", domain.overviewUrl)

        val ipv6 = ConnectionConfig.parse("https", "[2001:db8::1]", "5800", "x").config!!
        assertEquals("https://[2001:db8::1]:5800/?token=x", ipv6.overviewUrl)
        assertEquals("[2001:db8::1]", ipv6.displayHost)

        val idn = ConnectionConfig.parse("https", "例子.测试", "443", "x").config!!
        assertEquals("xn--fsqu00a.xn--0zwm56d", idn.host)
    }

    @Test
    fun `rejects malformed hosts`() {
        val hosts = listOf(
            "http://192.168.1.25",
            "192.168.1.25/path",
            "192.168.1.25?x=1",
            "user@example.com",
            "127.1",
            "192.168.001.1",
            "999.1.1.1",
            "[2001:db8::1",
            "fe80::1%wlan0",
            "bad host.example",
        )
        hosts.forEach { host ->
            assertNull(host, ConnectionConfig.parse("https", host, "443", "x").config)
        }
    }

    @Test
    fun `validates decimal port range and nonempty token`() {
        listOf("", "+5800", "0", "65536", "abc", "1.5").forEach { port ->
            assertEquals(
                ConnectionInputError.PORT_INVALID,
                ConnectionConfig.parse("https", "example.com", port, "x").error,
            )
        }
        assertTrue(ConnectionConfig.parse("https", "example.com", "1", "x").config != null)
        assertTrue(ConnectionConfig.parse("https", "example.com", "65535", "x").config != null)
        assertEquals(
            ConnectionInputError.TOKEN_REQUIRED,
            ConnectionConfig.parse("https", "example.com", "443", "").error,
        )
    }
}
