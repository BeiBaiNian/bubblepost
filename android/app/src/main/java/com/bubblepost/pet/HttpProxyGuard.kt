package com.bubblepost.pet

import android.content.Context
import android.net.ConnectivityManager
import java.net.Proxy
import java.net.ProxySelector
import java.net.URI

/** 明文 HTTP 面板不能经过设备代理或 PAC，否则完整 token URL 会离开目标服务器。 */
object HttpProxyGuard {
    fun hasExplicitProxy(context: Context, config: ConnectionConfig): Boolean {
        if (config.scheme != "http") return false
        return try {
            val manager = context.getSystemService(ConnectivityManager::class.java)
            @Suppress("DEPRECATION")
            val proxy = manager?.defaultProxy
            val hasPac = proxy?.pacFileUrl?.toString()?.isNotBlank() == true
            if (proxy != null && (!proxy.host.isNullOrBlank() || hasPac)) return true
            if (!System.getProperty("http.proxyHost").isNullOrBlank()) return true
            ProxySelector.getDefault()?.select(URI(config.origin))?.any { it.type() != Proxy.Type.DIRECT } == true
        } catch (_: Exception) {
            // 无法确认代理路径时，明文连接按失败关闭处理。
            true
        }
    }
}
