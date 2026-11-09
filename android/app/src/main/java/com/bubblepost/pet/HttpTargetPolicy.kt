package com.bubblepost.pet

import java.net.InetAddress

object HttpTargetPolicy {
    /** HTTP 允许内网或公网数字 IP；域名必须走 HTTPS，以避免 DNS 重绑定泄露明文 token。 */
    fun requireDirectTarget(config: ConnectionConfig) {
        if (config.scheme != "http") return
        val isNumericLiteral = ':' in config.host || config.host.all { it.isDigit() || it == '.' }
        if (!isNumericLiteral) throw NonDirectHttpTargetException()
        val addresses = InetAddress.getAllByName(config.host)
        if (addresses.size != 1 || addresses[0].isAnyLocalAddress || addresses[0].isMulticastAddress) {
            throw NonDirectHttpTargetException()
        }
    }
}

class NonDirectHttpTargetException : Exception()
