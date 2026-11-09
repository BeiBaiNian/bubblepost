package com.bubblepost.pet

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.spec.GCMParameterSpec

sealed interface CredentialLoadResult {
    data class Found(val config: ConnectionConfig) : CredentialLoadResult
    data object Missing : CredentialLoadResult
    data object Invalid : CredentialLoadResult
}

/** SharedPreferences 只保存密文；明文 token 不写入磁盘、备份或日志。 */
class CredentialStore(context: Context) {
    private val preferences = context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    fun load(): CredentialLoadResult {
        val scheme = preferences.getString(KEY_SCHEME, null)
        val host = preferences.getString(KEY_HOST, null)
        val port = preferences.getInt(KEY_PORT, 0)
        val encrypted = preferences.getString(KEY_TOKEN, null)
        val iv = preferences.getString(KEY_IV, null)
        if (scheme == null && host == null && encrypted == null && iv == null) {
            return CredentialLoadResult.Missing
        }
        if (scheme == null || host == null || encrypted == null || iv == null || port !in 1..65535) {
            clear()
            return CredentialLoadResult.Invalid
        }
        return try {
            val cipher = Cipher.getInstance("AES/GCM/NoPadding")
            cipher.init(
                Cipher.DECRYPT_MODE,
                requireNotNull(secretKey()),
                GCMParameterSpec(GCM_TAG_BITS, Base64.decode(iv, Base64.NO_WRAP)),
            )
            val token = String(
                cipher.doFinal(Base64.decode(encrypted, Base64.NO_WRAP)),
                Charsets.UTF_8,
            )
            val parsed = ConnectionConfig.parse(scheme, host, port.toString(), token)
            if (parsed.config == null) {
                clear()
                CredentialLoadResult.Invalid
            } else {
                CredentialLoadResult.Found(parsed.config)
            }
        } catch (_: Exception) {
            clear()
            CredentialLoadResult.Invalid
        }
    }

    fun save(config: ConnectionConfig): Boolean = try {
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, secretKey(create = true))
        val encrypted = cipher.doFinal(config.token.toByteArray(Charsets.UTF_8))
        val saved = preferences.edit()
            .putString(KEY_SCHEME, config.scheme)
            .putString(KEY_HOST, config.host)
            .putInt(KEY_PORT, config.port)
            .putString(KEY_TOKEN, Base64.encodeToString(encrypted, Base64.NO_WRAP))
            .putString(KEY_IV, Base64.encodeToString(cipher.iv, Base64.NO_WRAP))
            .commit()
        if (!saved) {
            clear()
        }
        saved
    } catch (_: Exception) {
        clear()
        false
    }

    fun hasSavedConnection(): Boolean = preferences.contains(KEY_TOKEN)

    fun clear() {
        try {
            preferences.edit().clear().commit()
        } catch (_: Exception) {
            // 不输出存储异常；Keystore 清理仍会继续。
        }
        try {
            val keyStore = KeyStore.getInstance(ANDROID_KEY_STORE).apply { load(null) }
            if (keyStore.containsAlias(KEY_ALIAS)) keyStore.deleteEntry(KEY_ALIAS)
        } catch (_: Exception) {
            // 下次保存会替换损坏状态。
        }
    }

    private fun secretKey(create: Boolean = false) = try {
        val keyStore = KeyStore.getInstance(ANDROID_KEY_STORE).apply { load(null) }
        if (keyStore.containsAlias(KEY_ALIAS)) {
            (keyStore.getEntry(KEY_ALIAS, null) as KeyStore.SecretKeyEntry).secretKey
        } else if (create) {
            val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, ANDROID_KEY_STORE)
            generator.init(
                KeyGenParameterSpec.Builder(
                    KEY_ALIAS,
                    KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT,
                )
                    .setKeySize(256)
                    .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                    .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                    .build(),
            )
            generator.generateKey()
        } else {
            null
        }
    } catch (_: Exception) {
        null
    }

    companion object {
        private const val PREFS_NAME = "bubblepost_connection"
        private const val ANDROID_KEY_STORE = "AndroidKeyStore"
        private const val KEY_ALIAS = "bubblepost.connection.v1"
        private const val KEY_SCHEME = "scheme"
        private const val KEY_HOST = "host"
        private const val KEY_PORT = "port"
        private const val KEY_TOKEN = "token_ciphertext"
        private const val KEY_IV = "token_iv"
        private const val GCM_TAG_BITS = 128
    }
}
