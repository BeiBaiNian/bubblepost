package com.bubblepost.pet

import java.net.IDN
import java.net.Inet6Address
import java.net.InetAddress
import java.net.URI
import java.net.URLEncoder

enum class ConnectionInputError {
    HOST_REQUIRED,
    HOST_INVALID,
    PORT_INVALID,
    TOKEN_REQUIRED,
}

data class ConnectionParseResult(
    val config: ConnectionConfig? = null,
    val error: ConnectionInputError? = null,
)

/** 一个已验证的服务器身份。token 只存在于此内存对象或 Keystore 密文中。 */
data class ConnectionConfig(
    val scheme: String,
    val host: String,
    val port: Int,
    val token: String,
) {
    val origin: String
        get() = URI(scheme, null, host, port, null, null, null).toASCIIString()

    val overviewUrl: String
        get() = buildString {
            append(URI(scheme, null, host, port, "/", null, null).toASCIIString())
            append("?token=")
            append(URLEncoder.encode(token, Charsets.UTF_8.name()))
        }

    val displayHost: String
        get() = if (':' in host) "[$host]" else host

    fun sameServer(other: ConnectionConfig): Boolean =
        scheme == other.scheme && host == other.host && port == other.port

    override fun toString(): String =
        "ConnectionConfig(scheme=$scheme, host=$host, port=$port, token=***)"

    companion object {
        fun parse(scheme: String, rawHost: String, rawPort: String, token: String): ConnectionParseResult {
            if (rawHost.isBlank()) return ConnectionParseResult(error = ConnectionInputError.HOST_REQUIRED)
            val host = normalizeHost(rawHost.trim())
                ?: return ConnectionParseResult(error = ConnectionInputError.HOST_INVALID)
            val normalizedScheme = scheme.lowercase()
            if (normalizedScheme !in setOf("http", "https")) {
                return ConnectionParseResult(error = ConnectionInputError.HOST_INVALID)
            }
            val normalizedPort = rawPort.trim()
            val port = normalizedPort.toIntOrNull()
            if (normalizedPort.any { !it.isDigit() } || normalizedPort.isEmpty() ||
                port == null || port !in 1..65535
            ) {
                return ConnectionParseResult(error = ConnectionInputError.PORT_INVALID)
            }
            if (token.isEmpty()) return ConnectionParseResult(error = ConnectionInputError.TOKEN_REQUIRED)
            return ConnectionParseResult(config = ConnectionConfig(normalizedScheme, host, port, token))
        }

        fun normalizeHost(raw: String): String? {
            if (raw.isEmpty() || raw.any { it.isWhitespace() }) return null
            if (raw.any { it in "/@?#" }) return null
            var value = raw
            if (value.startsWith("[") && value.endsWith("]")) {
                value = value.substring(1, value.length - 1)
            }
            if (value.any { it == '[' || it == ']' || it == '%' }) return null

            if (':' in value) {
                return try {
                    val address = InetAddress.getByName(value)
                    if (address is Inet6Address) value.lowercase() else null
                } catch (_: Exception) {
                    null
                }
            }

            if (value.all { it.isDigit() || it == '.' }) {
                return if (isValidIpv4(value)) value else null
            }

            return try {
                val withoutRootDot = value.removeSuffix(".")
                val ascii = IDN.toASCII(withoutRootDot, IDN.USE_STD3_ASCII_RULES).lowercase()
                if (ascii.isEmpty() || ascii.length > 253) return null
                val labels = ascii.split('.')
                if (labels.any { label ->
                        label.isEmpty() || label.length > 63 ||
                            !label.first().isLetterOrDigit() || !label.last().isLetterOrDigit() ||
                            label.any { !it.isLetterOrDigit() && it != '-' }
                    }
                ) {
                    null
                } else {
                    ascii
                }
            } catch (_: IllegalArgumentException) {
                null
            }
        }

        private fun isValidIpv4(value: String): Boolean {
            val parts = value.split('.')
            if (parts.size != 4) return false
            return parts.all { part ->
                part.isNotEmpty() && part.length <= 3 &&
                    (part.length == 1 || !part.startsWith('0')) &&
                    part.all { it.isDigit() } && part.toInt() in 0..255
            }
        }
    }
}

/** 协议、规范化主机和有效端口必须全部一致，忽略路径与查询串。 */
object OriginPolicy {
    /** 只允许当前 HTTP/HTTPS 实例、精确验证路径和一个短期能力令牌；不能携带管理 token。 */
    fun isQQVerificationRequest(config: ConnectionConfig, rawUrl: String): Boolean {
        if (!isSameOrigin(config, rawUrl)) return false
        val uri = try { URI(rawUrl) } catch (_: Exception) { return false }
        return uri.rawPath == "/qq/verify" && uri.fragment == null &&
            Regex("entry=[A-Za-z0-9_-]{43}").matches(uri.rawQuery.orEmpty())
    }

    fun isSameOrigin(config: ConnectionConfig, rawUrl: String): Boolean {
        val uri = try {
            URI(rawUrl)
        } catch (_: Exception) {
            return false
        }
        if (uri.userInfo != null || uri.scheme == null || uri.host == null) return false
        val scheme = uri.scheme.lowercase()
        if (scheme != config.scheme || scheme !in setOf("http", "https")) return false
        val host = ConnectionConfig.normalizeHost(uri.host) ?: return false
        val defaultPort = if (scheme == "https") 443 else 80
        val port = if (uri.port == -1) defaultPort else uri.port
        return host == config.host && port == config.port
    }

    fun isAllowedNavigation(config: ConnectionConfig, rawUrl: String): Boolean =
        rawUrl == "about:blank" || isSameOrigin(config, rawUrl)

    /** 只有合法且非同源的绝对 HTTP(S) 地址才能交给系统浏览器。 */
    fun shouldOpenExternally(config: ConnectionConfig, rawUrl: String): Boolean {
        if (isSameOrigin(config, rawUrl)) return false
        val uri = try {
            URI(rawUrl)
        } catch (_: Exception) {
            return false
        }
        val scheme = uri.scheme?.lowercase()
        if (scheme !in setOf("http", "https") || uri.isOpaque || uri.host == null) return false
        if (uri.userInfo != null || ConnectionConfig.normalizeHost(uri.host) == null) return false
        return uri.port == -1 || uri.port in 1..65535
    }

    fun isConnectionSettingsRequest(config: ConnectionConfig, rawUrl: String): Boolean {
        if (!isSameOrigin(config, rawUrl)) return false
        val uri = try {
            URI(rawUrl)
        } catch (_: Exception) {
            return false
        }
        return uri.path == "/settings" && uri.query.orEmpty().split('&').contains("connection=1")
    }
}
