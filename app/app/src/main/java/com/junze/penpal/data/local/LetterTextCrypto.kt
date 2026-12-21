package com.junze.penpal.data.local

import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/**
 * AES-256-GCM encryption for cached letter text (audit H5).
 *
 * The key lives in the Android Keystore and never leaves it
 * ([KEY_ALIAS]); only ciphertext is stored in Room. Format on disk:
 * Base64( 12-byte random IV || ciphertext+tag ). A fresh IV is
 * generated per value (GCM requires never reusing an IV with the
 * same key), so identical letters encrypt differently.
 *
 * Failure mode: if the Keystore key is gone (e.g. the user removed
 * the lock screen on a device that had authentication-bound keys —
 * this key is NOT authentication-bound, so that should not happen)
 * or the stored value is corrupt / from an older plaintext version,
 * [decrypt] throws and the Room converter maps it to "" — the cached
 * copy is unusable, but the server still holds the letter and the
 * next refresh re-downloads it. Nothing is ever written back in
 * plaintext.
 */
object LetterTextCrypto {

    private const val KEY_ALIAS = "penpal_letter_key"
    private const val TRANSFORMATION = "AES/GCM/NoPadding"
    private const val IV_BYTES = 12
    private const val TAG_BITS = 128

    // Synchronised: concurrent first use must not race key creation
    // under the same alias (review2 P2).
    @Synchronized
    private fun getOrCreateKey(): SecretKey {
        val keyStore = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        (keyStore.getEntry(KEY_ALIAS, null) as? KeyStore.SecretKeyEntry)?.secretKey?.let {
            return it
        }
        val keyGenerator = KeyGenerator.getInstance(
            KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore"
        )
        keyGenerator.init(
            KeyGenParameterSpec.Builder(
                KEY_ALIAS,
                KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT
            )
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setRandomizedEncryptionRequired(true)
                .build()
        )
        return keyGenerator.generateKey()
    }

    /** Encrypts [plain] to the Base64 storage format. Never returns plaintext. */
    fun encrypt(plain: String): String {
        val cipher = Cipher.getInstance(TRANSFORMATION)
        cipher.init(Cipher.ENCRYPT_MODE, getOrCreateKey())
        val iv = cipher.iv
        require(iv.size == IV_BYTES) { "unexpected GCM IV length ${iv.size}" }
        val ciphertext = cipher.doFinal(plain.toByteArray(Charsets.UTF_8))
        val combined = ByteArray(IV_BYTES + ciphertext.size)
        iv.copyInto(combined, 0)
        ciphertext.copyInto(combined, IV_BYTES)
        return Base64.encodeToString(combined, Base64.NO_WRAP)
    }

    /** Decrypts the storage format back to plaintext. Throws on any
     * corrupt / foreign value — callers treat that as "cached copy lost". */
    fun decrypt(encoded: String): String {
        val combined = Base64.decode(encoded, Base64.DEFAULT)
        require(combined.size > IV_BYTES) { "ciphertext too short" }
        val iv = combined.copyOfRange(0, IV_BYTES)
        val ciphertext = combined.copyOfRange(IV_BYTES, combined.size)
        val cipher = Cipher.getInstance(TRANSFORMATION)
        cipher.init(
            Cipher.DECRYPT_MODE,
            getOrCreateKey(),
            GCMParameterSpec(TAG_BITS, iv)
        )
        return String(cipher.doFinal(ciphertext), Charsets.UTF_8)
    }
}
