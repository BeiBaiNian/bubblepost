package com.bubblepost.pet

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class OriginPolicyTest {
    private val config = ConnectionConfig("https", "panel.example", 443, "secret")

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
