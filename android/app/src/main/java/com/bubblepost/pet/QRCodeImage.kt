package com.bubblepost.pet

import java.util.Base64

/** 校验 WebView 传来的二维码 PNG；不读取 URL、文件或任何面板凭据。 */
object QRCodeImage {
    private const val PREFIX = "data:image/png;base64,"
    private const val MAX_DATA_URL_CHARS = 1_500_000
    private const val MAX_IMAGE_BYTES = 1024 * 1024
    private val PNG_MAGIC = byteArrayOf(
        0x89.toByte(), 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a,
    )

    fun decodeDataUrl(dataUrl: String): ByteArray {
        require(dataUrl.length <= MAX_DATA_URL_CHARS) { "QR image is too large" }
        require(dataUrl.startsWith(PREFIX)) { "Only PNG data URLs are accepted" }
        val encoded = dataUrl.substring(PREFIX.length)
        val bytes = Base64.getDecoder().decode(encoded)
        require(bytes.isNotEmpty() && bytes.size <= MAX_IMAGE_BYTES) { "QR image is too large" }
        require(bytes.size >= PNG_MAGIC.size && PNG_MAGIC.indices.all { bytes[it] == PNG_MAGIC[it] }) {
            "Invalid PNG signature"
        }
        return bytes
    }
}
