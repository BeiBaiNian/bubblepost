package com.bubblepost.pet

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class OriginPolicyTest {
    private val config = ConnectionConfig("https", "panel.example", 443, "secret")

    @Test
    fun `only scoped same origin QQ verification leaves the WebView`() {
        val entry = "a".repeat(43)
        assertTrue(OriginPolicy.isQQVerificationRequest(config, "https://panel.example/qq/verify?entry=$entry"))
        listOf(
            "https://other.example/qq/verify?entry=$entry",
            "https://panel.example/qq/verify?entry=$entry&token=secret",
            "https://panel.example/qq/verify?entry=$entry&entry=$entry",
            "https://panel.example/qq/verify?token=secret",
            "https://panel.example/qq/verify?entry=short",
            "https://panel.example/qq/verify/submit?entry=$entry",
            "https://panel.example/qq/%76erify?entry=$entry",
            "https://panel.example/qq/verify?entry=$entry#x",
            "http://panel.example/qq/verify?entry=$entry",
        ).forEach { assertFalse(OriginPolicy.isQQVerificationRequest(config, it)) }
        val http = ConnectionConfig("http", "192.0.2.12", 5800, "secret")
        assertTrue(OriginPolicy.isQQVerificationRequest(http, "http://192.0.2.12:5800/qq/verify?entry=$entry"))
        assertFalse(OriginPolicy.isQQVerificationRequest(http, "http://192.0.2.12/qq/verify?entry=$entry"))
        assertFalse(OriginPolicy.isQQVerificationRequest(http, "http://192.0.2.12:5800/qq/verify?entry=$entry&token=secret"))
        assertFalse(OriginPolicy.isQQVerificationRequest(http, "https://192.0.2.12:5800/qq/verify?entry=$entry"))
        assertFalse(OriginPolicy.isSameOrigin(config, "https://captcha.gtimg.com/TCaptcha.js"))
    }

    @Test
    fun `allows only exact scheme host and effective port`() {
        assertTrue(OriginPolicy.isSameOrigin(config, "https://panel.example/quota?token=secret"))
        assertTrue(OriginPolicy.isSameOrigin(config, "https://PANEL.EXAMPLE:443/assets/admin.css?v=1"))
        assertFalse(OriginPolicy.isSameOrigin(config, "http://panel.example/"))
        assertFalse(OriginPolicy.isSameOrigin(config, "https://panel.example:444/"))
        assertFalse(OriginPolicy.isSameOrigin(config, "https://other.example/"))
        assertFalse(OriginPolicy.isSameOrigin(config, "https://sub.panel.example/"))
        assertFalse(OriginPolicy.isSameOrigin(config, "https://user@panel.example/"))
    }

    @Test
    fun `blocks non HTTP schemes and external navigations`() {
        listOf("file:///sdcard/x", "content://downloads/x", "javascript:alert(1)", "data:text/html,x").forEach {
            assertFalse(OriginPolicy.isSameOrigin(config, it))
            assertFalse(OriginPolicy.isAllowedNavigation(config, it))
        }
        assertTrue(OriginPolicy.isAllowedNavigation(config, "about:blank"))
        assertFalse(OriginPolicy.isAllowedNavigation(config, "https://other.example/"))
    }

    @Test
    fun `allows valid external HTTP navigations to use the system browser`() {
        val oauthUrl = "https://login.example/oauth/authorize?client_id=bubblepost&state=opaque"
        assertTrue(OriginPolicy.shouldOpenExternally(config, oauthUrl))
        assertTrue(OriginPolicy.shouldOpenExternally(config, "http://login.example:8080/login"))
        assertFalse(OriginPolicy.isAllowedNavigation(config, oauthUrl))
        assertFalse(OriginPolicy.shouldOpenExternally(config, "https://user@login.example/"))
        assertFalse(OriginPolicy.shouldOpenExternally(config, "https://login.example:99999/"))
    }

    @Test
    fun `keeps dangerous schemes out of external browser navigation`() {
        listOf(
            "file:///sdcard/x",
            "content://downloads/x",
            "javascript:alert(1)",
            "data:text/html,x",
            "intent://scan/#Intent;scheme=https;end",
            "ftp://login.example/file",
        ).forEach {
            assertFalse(OriginPolicy.shouldOpenExternally(config, it))
        }
    }

    @Test
    fun `does not externally open same origin or about blank`() {
        assertFalse(OriginPolicy.shouldOpenExternally(config, config.overviewUrl))
        assertFalse(OriginPolicy.shouldOpenExternally(config, "https://panel.example/settings?token=secret"))
        assertFalse(OriginPolicy.shouldOpenExternally(config, "about:blank"))
    }

    @Test
    fun `recognizes only same origin native connection settings links`() {
        assertTrue(OriginPolicy.isConnectionSettingsRequest(config, "https://panel.example/settings?connection=1&token=secret"))
        assertTrue(OriginPolicy.isConnectionSettingsRequest(config, "https://panel.example/settings?token=secret&connection=1"))
        assertFalse(OriginPolicy.isConnectionSettingsRequest(config, "https://panel.example/settings?token=secret"))
        assertFalse(OriginPolicy.isConnectionSettingsRequest(config, "https://panel.example/memory?connection=1"))
        assertFalse(OriginPolicy.isConnectionSettingsRequest(config, "https://other.example/settings?connection=1"))
    }

    @Test
    fun `handles IPv6 origins without confusing brackets`() {
        val ipv6 = ConnectionConfig("http", "fd00::25", 5800, "x")
        assertTrue(OriginPolicy.isSameOrigin(ipv6, "http://[fd00::25]:5800/stickers?token=x"))
        assertFalse(OriginPolicy.isSameOrigin(ipv6, "http://[fd00::26]:5800/"))
        assertFalse(OriginPolicy.isSameOrigin(ipv6, "http://fd00::25:5800/"))
    }
}
