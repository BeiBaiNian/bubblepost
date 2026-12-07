package com.bubblepost.pet

import android.content.Context
import android.net.ConnectivityManager
import java.net.Proxy
import java.net.ProxySelector
import java.net.URI

/** 明文 HTTP 面板不能经过设备代理或 PAC，否则完整 token URL 会离开目标服务器。 */
object HttpProxyGuard {
    fun hasExplicitProxy(context: Context, config: ConnectionConfig): Boolean = hasHttpProxy(
        config.scheme,
        deviceProxy = {
            val manager = context.getSystemService(ConnectivityManager::class.java)
            @Suppress("DEPRECATION")
            val proxy = manager?.defaultProxy
            proxy?.host to proxy?.pacFileUrl?.toString()
        },
        systemProxyHost = { System.getProperty("http.proxyHost") },
        selectedProxies = { ProxySelector.getDefault()?.select(URI(config.origin)) },
    )
}

internal fun hasHttpProxy(
    scheme: String,
    deviceProxy: () -> Pair<String?, String?>,
    systemProxyHost: () -> String?,
    selectedProxies: () -> List<Proxy>?,
): Boolean {
    if (scheme != "http") return false
    return try {
        val (host, pacUrl) = deviceProxy()
        !host.isNullOrBlank() || !pacUrl.isNullOrBlank() || !systemProxyHost().isNullOrBlank() ||
            selectedProxies()?.any { it.type() != Proxy.Type.DIRECT } == true
    } catch (_: Exception) {
        // 无法确认代理路径时，明文连接按失败关闭处理。
        true
    }
}
