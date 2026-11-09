package com.bubblepost.pet

import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket
import java.nio.charset.StandardCharsets
import kotlin.concurrent.thread
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ConnectionTesterTest {
    @Test
    fun `recognizes BubblePost application marker regardless of attribute order`() {
        assertTrue(ConnectionTester.hasApplicationMarker("<meta name=\"application-name\" content=\"BubblePost\">"))
        assertTrue(ConnectionTester.hasApplicationMarker("<META content='BubblePost' name='application-name'>"))
        assertFalse(ConnectionTester.hasApplicationMarker("<meta name=\"application-name\" content=\"Other\">"))
        assertFalse(ConnectionTester.hasApplicationMarker("<title>BubblePost</title>"))
    }

    @Test
    fun `sends special token characters only in the encoded query`() {
        var rawQuery: String? = null
        withServer(200, MARKER, onRequest = { rawQuery = it }) {
            val config = ConnectionConfig("http", "127.0.0.1", address.port, "a+b&c=d")
            val result = ConnectionTester().test(config)
            assertTrue(result is ConnectionTestResult.Success)
            assertEquals("token=a%2Bb%26c%3Dd", rawQuery)
        }
    }

    @Test
    fun `cancelled call returns before opening a connection`() {
        val call = ConnectionTester().newCall()
        call.cancel()
        val result = call.test(ConnectionConfig("https", "example.com", 443, "x"))
        assertEquals(ConnectionFailure.NETWORK, (result as ConnectionTestResult.Failure).reason)
    }

    @Test
    fun `classifies token redirects other services and HTTP failures`() {
        withServer(403, "denied") {
            val result = tester().test(config())
            assertEquals(ConnectionFailure.TOKEN, (result as ConnectionTestResult.Failure).reason)
        }
        withServer(302, "", location = "https://example.com/") {
            val result = tester().test(config())
            assertEquals(ConnectionFailure.REDIRECT, (result as ConnectionTestResult.Failure).reason)
        }
        withServer(200, "<html>not a panel</html>") {
            val result = tester().test(config())
            assertEquals(ConnectionFailure.INCOMPATIBLE_PANEL, (result as ConnectionTestResult.Failure).reason)
        }
        withServer(500, "error") {
            val result = tester().test(config())
            val failure = result as ConnectionTestResult.Failure
            assertEquals(ConnectionFailure.HTTP_STATUS, failure.reason)
            assertEquals(500, failure.statusCode)
        }
    }

    private fun withServer(
        status: Int,
        body: String,
        location: String? = null,
        onRequest: (String?) -> Unit = {},
        block: StubHttpServer.() -> Unit,
    ) {
        StubHttpServer(status, body, location, onRequest).use { server ->
            server.block()
        }
    }

    private fun StubHttpServer.config() = ConnectionConfig("http", "127.0.0.1", address.port, "token")
    private fun tester() = ConnectionTester()

    /** 自包含的 HTTP 桩服务器，避免依赖 jdk.httpserver 模块，离线环境也能编译运行。 */
    private class StubHttpServer(
        private val status: Int,
        private val body: String,
        private val location: String?,
        private val onRequest: (String?) -> Unit,
    ) : AutoCloseable {
        private val serverSocket = ServerSocket(0, 16, InetAddress.getByName("127.0.0.1"))

        @Volatile
        private var closed = false

        private val acceptThread: Thread

        val address: InetSocketAddress
            get() = InetSocketAddress("127.0.0.1", serverSocket.localPort)

        init {
            acceptThread = thread(start = true, isDaemon = true, name = "stub-http-server") {
                while (!closed) {
                    val socket = try {
                        serverSocket.accept()
                    } catch (_: Exception) {
                        break
                    }
                    runCatching { serve(socket) }
                }
            }
        }

        private fun serve(socket: Socket) {
            socket.soTimeout = 5_000
            socket.use { peer ->
                val reader = BufferedReader(InputStreamReader(peer.getInputStream(), StandardCharsets.ISO_8859_1))
                val requestLine = reader.readLine().orEmpty()
                while (true) {
                    val headerLine = reader.readLine()
                    if (headerLine.isNullOrEmpty()) break
                }
                val target = requestLine.split(' ').getOrNull(1).orEmpty()
                val rawQuery = target.substringAfter('?', "")
                onRequest(rawQuery.ifEmpty { null })

                val bodyBytes = body.toByteArray(StandardCharsets.UTF_8)
                val head = buildString {
                    append("HTTP/1.1 ").append(status).append(" Stub\r\n")
                    append("Content-Type: text/html; charset=utf-8\r\n")
                    if (location != null) append("Location: ").append(location).append("\r\n")
                    append("Content-Length: ").append(bodyBytes.size).append("\r\n")
                    append("Connection: close\r\n\r\n")
                }
                val output = peer.getOutputStream()
                output.write(head.toByteArray(StandardCharsets.ISO_8859_1))
                output.write(bodyBytes)
                output.flush()
            }
        }

        override fun close() {
            closed = true
            runCatching { serverSocket.close() }
            acceptThread.join(2_000)
        }
    }

    companion object {
        private const val MARKER = "<html><head><meta name=\"application-name\" content=\"BubblePost\"></head></html>"
    }
}
