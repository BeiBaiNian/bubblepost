package com.bubblepost.pet

import java.io.IOException
import java.net.HttpURLConnection
import java.net.Proxy
import java.net.SocketTimeoutException
import java.net.URL
import javax.net.ssl.SSLException

enum class ConnectionFailure {
    TIMEOUT,
    CERTIFICATE,
    TOKEN,
    INCOMPATIBLE_PANEL,
    REDIRECT,
    NETWORK,
    HTTP_TARGET_UNSUPPORTED,
    HTTP_STATUS,
}

sealed interface ConnectionTestResult {
    data class Success(val config: ConnectionConfig) : ConnectionTestResult
    data class Failure(val reason: ConnectionFailure, val statusCode: Int? = null) : ConnectionTestResult
}

class ConnectionTester {
    fun test(config: ConnectionConfig): ConnectionTestResult = newCall().test(config)

    fun newCall() = ConnectionTestCall()

    companion object {
        private val metaTag = Regex("<meta\\s+[^>]*>", RegexOption.IGNORE_CASE)

        fun hasApplicationMarker(html: String): Boolean = metaTag.findAll(html).any { match ->
            attribute(match.value, "name").equals("application-name", ignoreCase = true) &&
                attribute(match.value, "content") == "BubblePost"
        }

        private fun attribute(tag: String, name: String): String {
            val pattern = Regex(
                "(?:^|\\s)" + Regex.escape(name) +
                    "\\s*=\\s*(?:\\\"([^\\\"]*)\\\"|'([^']*)'|([^\\s>]+))",
                RegexOption.IGNORE_CASE,
            )
            val match = pattern.find(tag) ?: return ""
            return match.groups[1]?.value ?: match.groups[2]?.value ?: match.groups[3]?.value.orEmpty()
        }
    }
}

class ConnectionTestCall {
    @Volatile
    private var connection: HttpURLConnection? = null

    @Volatile
    private var cancelled = false

    fun cancel() {
        cancelled = true
        connection?.disconnect()
    }

    fun test(config: ConnectionConfig): ConnectionTestResult {
        if (cancelled) return ConnectionTestResult.Failure(ConnectionFailure.NETWORK)
        return try {
            HttpTargetPolicy.requireDirectTarget(config)
            val url = URL(config.overviewUrl)
            val rawConnection = if (config.scheme == "http") {
                // 明文 HTTP token 不经过系统代理，只允许直连目标 IP。
                url.openConnection(Proxy.NO_PROXY)
            } else {
                url.openConnection()
            }
            val current = (rawConnection as HttpURLConnection).apply {
                instanceFollowRedirects = false
                connectTimeout = CONNECT_TIMEOUT_MS
                readTimeout = READ_TIMEOUT_MS
                useCaches = false
                requestMethod = "GET"
                setRequestProperty("Accept", "text/html")
                setRequestProperty("Accept-Encoding", "identity")
                setRequestProperty("User-Agent", "BubblePost-Android/1.0")
            }
            connection = current
            if (cancelled) {
                current.disconnect()
                return ConnectionTestResult.Failure(ConnectionFailure.NETWORK)
            }
            when (val status = current.responseCode) {
                200 -> {
                    val contentType = current.contentType.orEmpty()
                    val body = current.inputStream.bufferedReader(Charsets.UTF_8).use { reader ->
                        val output = StringBuilder()
                        val buffer = CharArray(4096)
                        while (output.length < MAX_RESPONSE_CHARS) {
                            val length = reader.read(buffer, 0, minOf(buffer.size, MAX_RESPONSE_CHARS - output.length))
                            if (length < 0) break
                            output.append(buffer, 0, length)
                        }
                        output.toString()
                    }
                    if ("text/html" in contentType.lowercase() && ConnectionTester.hasApplicationMarker(body)) {
                        ConnectionTestResult.Success(config)
                    } else {
                        ConnectionTestResult.Failure(ConnectionFailure.INCOMPATIBLE_PANEL, status)
                    }
                }
                403 -> ConnectionTestResult.Failure(ConnectionFailure.TOKEN, status)
                in 300..399 -> ConnectionTestResult.Failure(ConnectionFailure.REDIRECT, status)
                401, 404 -> ConnectionTestResult.Failure(ConnectionFailure.INCOMPATIBLE_PANEL, status)
                else -> ConnectionTestResult.Failure(ConnectionFailure.HTTP_STATUS, status)
            }
        } catch (_: NonDirectHttpTargetException) {
            ConnectionTestResult.Failure(ConnectionFailure.HTTP_TARGET_UNSUPPORTED)
        } catch (_: SocketTimeoutException) {
            ConnectionTestResult.Failure(ConnectionFailure.TIMEOUT)
        } catch (_: SSLException) {
            ConnectionTestResult.Failure(ConnectionFailure.CERTIFICATE)
        } catch (_: IOException) {
            ConnectionTestResult.Failure(ConnectionFailure.NETWORK)
        } catch (_: IllegalArgumentException) {
            ConnectionTestResult.Failure(ConnectionFailure.NETWORK)
        } catch (_: SecurityException) {
            ConnectionTestResult.Failure(ConnectionFailure.NETWORK)
        } finally {
            connection?.disconnect()
            connection = null
        }
    }

    companion object {
        private const val CONNECT_TIMEOUT_MS = 8_000
        private const val READ_TIMEOUT_MS = 10_000
        private const val MAX_RESPONSE_CHARS = 256 * 1024
    }
}
