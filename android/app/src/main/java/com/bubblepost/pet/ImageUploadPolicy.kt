package com.bubblepost.pet

internal object ImageUploadPolicy {
    const val MAX_BYTES = 5L * 1024L * 1024L
    val mimeTypes = setOf("image/png", "image/jpeg", "image/gif", "image/webp")
    private val extensions = setOf("png", "jpg", "jpeg", "gif", "webp")

    fun allowsType(mimeType: String?, displayName: String): Boolean {
        val mime = mimeType?.lowercase()
        return when (mime) {
            null, "application/octet-stream" -> displayName.substringAfterLast('.', "").lowercase() in extensions
            else -> mime in mimeTypes
        }
    }

    fun allowsSize(size: Long): Boolean = size in 1..MAX_BYTES
}
