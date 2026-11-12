package com.bubblepost.pet

import java.util.Base64
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertThrows
import org.junit.Test

class QRCodeImageTest {
    private val png = byteArrayOf(
        0x89.toByte(), 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 1, 2, 3,
    )

    @Test
    fun decodesPngDataUrl() {
        val value = "data:image/png;base64," + Base64.getEncoder().encodeToString(png)
        assertArrayEquals(png, QRCodeImage.decodeDataUrl(value))
    }

    @Test
    fun rejectsNonPngAndInvalidSignature() {
        assertThrows(IllegalArgumentException::class.java) {
            QRCodeImage.decodeDataUrl("data:image/jpeg;base64,AA==")
        }
        val invalid = "data:image/png;base64," + Base64.getEncoder().encodeToString(byteArrayOf(1, 2, 3))
        assertThrows(IllegalArgumentException::class.java) { QRCodeImage.decodeDataUrl(invalid) }
    }

    @Test
    fun rejectsOversizedInput() {
        assertThrows(IllegalArgumentException::class.java) {
            QRCodeImage.decodeDataUrl("data:image/png;base64," + "A".repeat(1_500_001))
        }
    }

    @Test
    fun prefixDoesNotAllowParameters() {
        assertThrows(IllegalArgumentException::class.java) {
            QRCodeImage.decodeDataUrl("data:image/png;charset=utf-8;base64,AA==")
        }
    }
}
