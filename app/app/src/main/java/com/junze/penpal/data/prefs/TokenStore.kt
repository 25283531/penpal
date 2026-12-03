package com.junze.penpal.data.prefs

import android.content.Context
import android.content.SharedPreferences
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey

/**
 * The auth token's home (audit H5).
 *
 * The token used to live in plaintext DataStore, where any backup
 * (or a USB-debug pull) could lift it and impersonate the account
 * forever. It now lives in EncryptedSharedPreferences (AndroidX
 * Security): keys in the Android Keystore, values AES-256-GCM.
 *
 * Failure mode: if the Keystore / EncryptedSharedPreferences cannot
 * be created on this device (broken Keystore, Robolectric unit
 * tests), the token is kept in memory only — it works for the
 * session and is forgotten on process death, so the user just signs
 * in again. It is NEVER written back to plaintext storage.
 */
class TokenStore(context: Context) {

    private val securePrefs: SharedPreferences? = try {
        val masterKey = MasterKey.Builder(context)
            .setKeyScheme(MasterKey.KeyScheme.AES256_GCM)
            .build()
        EncryptedSharedPreferences.create(
            context,
            FILE_NAME,
            masterKey,
            EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
            EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM
        )
    } catch (_: Exception) {
        null
    }

    /** In-memory fallback, used only when encrypted storage is
     * unavailable (see the class doc). Never persisted anywhere. */
    private var memoryToken: String? = null

    val encryptedStorageAvailable: Boolean get() = securePrefs != null

    fun getToken(): String? =
        securePrefs?.getString(KEY_TOKEN, null) ?: memoryToken

    fun saveToken(token: String?) {
        if (securePrefs != null) {
            securePrefs.edit().apply {
                if (token == null) remove(KEY_TOKEN) else putString(KEY_TOKEN, token)
            }.apply()
        } else {
            memoryToken = token
        }
    }

    companion object {
        private const val FILE_NAME = "penpal_secure_prefs"
        private const val KEY_TOKEN = "auth_token"
    }
}
