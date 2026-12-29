package com.junze.penpal.data.prefs

import android.content.Context
import androidx.datastore.core.DataStore
import androidx.datastore.preferences.core.Preferences
import androidx.datastore.preferences.core.booleanPreferencesKey
import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.stringPreferencesKey
import androidx.datastore.preferences.preferencesDataStore
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.map
import com.junze.penpal.data.local.LetterTextCrypto
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import java.security.MessageDigest
import java.util.UUID

private val Context.dataStore: DataStore<Preferences> by preferencesDataStore(name = "penpal_settings")

/**
 * Small persistent settings: device id, logged-in account email +
 * whether that email is verified.
 *
 * The auth token does NOT live here any more (audit H5): it lives
 * in [TokenStore] (EncryptedSharedPreferences). This class still
 * owns the token's Flow / save API so callers do not change, and it
 * runs the one-time migration of a token stored by an older version
 * in plaintext DataStore (see [migrateLegacyToken], called once
 * from PenpalApp.onCreate before anything reads the token).
 * The backend address is built into the app (ApiClient.DEFAULT_BASE_URL)
 * and is deliberately NOT stored here — the user cannot change it.
 */
class SettingsStore(context: Context) {

    // System language at construction (application context, never
    // wrapped by LocaleHelper): the default before the user picks
    // a language in-app. zh system -> Chinese, anything else ->
    // English (the two supported UI languages).
    private val systemLanguage: String =
        if (context.resources.configuration.locales[0].language == "zh") {
            LANGUAGE_DEFAULT
        } else {
            LANGUAGE_EN
        }

    private val store = context.applicationContext.dataStore
    private val tokenStore = TokenStore(context.applicationContext)

    val deviceId: Flow<String> = store.data.map { prefs ->
        prefs[KEY_DEVICE_ID] ?: ""
    }

    /**
     * The current auth token, from encrypted storage. Backed by a
     * StateFlow seeded at construction; [saveToken] keeps it in sync.
     */
    private val _token = MutableStateFlow(tokenStore.getToken())
    val token: Flow<String?> = _token.asStateFlow()

    /** Synchronous token for the Coil interceptor (photo requests
     * carry Authorization; life layers are per-user, review2 P1). */
    fun currentToken(): String? = _token.value

    val accountEmail: Flow<String?> = store.data.map { prefs -> prefs[KEY_ACCOUNT_EMAIL] }

    val emailVerified: Flow<Boolean> = store.data.map { prefs ->
        prefs[KEY_EMAIL_VERIFIED] ?: false
    }

    /** Virtual-world name (the name pen pals call the user by). Null
     * when no email account is registered / the name is not set yet. */
    val displayName: Flow<String?> = store.data.map { prefs -> prefs[KEY_DISPLAY_NAME] }

    /**
     * True once an email account has been registered / logged in on this
     * device. From then on the email account is the ONLY identity: the
     * anonymous device is retired and the app must never authenticate
     * anonymously again (its token 401s after the backend migration).
     */
    val anonymousRetired: Flow<Boolean> = store.data.map { prefs ->
        prefs[KEY_ANONYMOUS_RETIRED] ?: false
    }

    /**
     * App language: "zh" or "en". Before the user picks one in-app
     * it follows the system locale (zh -> Chinese, else English);
     * an explicit in-app choice is persisted and wins from then on.
     */
    val language: Flow<String> = store.data.map { prefs ->
        prefs[KEY_LANGUAGE] ?: systemLanguage
    }

    /** Per-character handwriting fonts (P1 §7). Default on; off =
     * every salutation/signature/envelope in the unified voice. */
    val characterFontsEnabled: Flow<Boolean> = store.data.map { prefs ->
        prefs[KEY_CHARACTER_FONTS] ?: true
    }

    suspend fun saveCharacterFontsEnabled(enabled: Boolean) {
        store.edit { it[KEY_CHARACTER_FONTS] = enabled }
    }

    /** Reduce motion (P1 §5.2): the posting animation becomes a
     * short fade. The system animator-duration setting is honoured
     * separately in the UI; either one alone reduces motion. */
    val reduceMotion: Flow<Boolean> = store.data.map { prefs ->
        prefs[KEY_REDUCE_MOTION] ?: false
    }

    suspend fun saveReduceMotion(enabled: Boolean) {
        store.edit { it[KEY_REDUCE_MOTION] = enabled }
    }

    /** Email whose unverified banner the user dismissed (P2). Keyed
     * by email so a different account sees its own banner again;
     * verification itself stays reachable from the account page. */
    val verifyBannerDismissedFor: Flow<String?> = store.data.map { prefs ->
        prefs[KEY_VERIFY_BANNER_DISMISSED_FOR]
    }

    suspend fun saveVerifyBannerDismissedFor(email: String?) {
        store.edit { prefs ->
            if (email == null) {
                prefs.remove(KEY_VERIFY_BANNER_DISMISSED_FOR)
            } else {
                prefs[KEY_VERIFY_BANNER_DISMISSED_FOR] = email
            }
        }
    }

    /**
     * Unsent letter draft for one character (P1 §5.1), so leaving
     * the write page by accident never loses a letter. Stored
     * encrypted with the same Keystore cipher as cached letter text
     * (audit H5: letter text never sits in plaintext) — a draft is
     * the most private text in the app. Decrypt failure (key gone /
     * corrupt) reads as no draft, never as garbage. Cleared on a
     * successful send; a failed send keeps it for the retry.
     */
    // Drafts are namespaced by account (review2 P1): account A's
    // unsent letter must never surface in account B on the same
    // install. Legacy un-namespaced keys are never read again and
    // are wiped by clearAllDrafts() on logout.
    // SHA-256 namespace (review round 2): the old 32-bit
    // hashCode() namespace could collide across accounts on the
    // same install and surface account A's draft in account B.
    // Legacy hashCode-keyed drafts are therefore NOT read or
    // migrated: a 32-bit namespace cannot prove which account a
    // legacy draft belongs to, so there is no safe migration —
    // reading one back could show another account's unsent
    // letter. They are simply abandoned (clearAllDrafts() still
    // wipes every draft_letter_* key, legacy included, on
    // logout); only the SHA-256 key is read, saved and cleared.
    private fun draftNamespace(prefs: Preferences): String {
        val email = prefs[KEY_ACCOUNT_EMAIL]?.lowercase() ?: return "anon"
        return MessageDigest.getInstance("SHA-256")
            .digest(email.toByteArray(Charsets.UTF_8))
            .joinToString("") { "%02x".format(it) }
    }

    fun draftLetter(characterId: String): Flow<String?> = store.data.map { prefs ->
        val encoded = prefs[draftKey(draftNamespace(prefs), characterId)]
        encoded?.let {
            runCatching { LetterTextCrypto.decrypt(it) }.getOrNull()
        }
    }

    /** All unsent drafts of the current account: characterId -> text.
     * Drives the mailbox "未发出的信" section. Other accounts'
     * namespaces are never read. */
    val allDrafts: Flow<Map<String, String>> = store.data.map { prefs ->
        val prefix = "draft_letter_" + draftNamespace(prefs) + "_"
        prefs.asMap().entries.mapNotNull { (key, value) ->
            if (!key.name.startsWith(prefix) || value !is String) {
                null
            } else {
                val text = runCatching {
                    LetterTextCrypto.decrypt(value)
                }.getOrNull()
                if (text.isNullOrBlank()) null
                else key.name.removePrefix(prefix) to text
            }
        }.toMap()
    }

    suspend fun saveDraftLetter(characterId: String, text: String) {
        if (text.isBlank()) {
            clearDraftLetter(characterId)
            return
        }
        val encoded = runCatching { LetterTextCrypto.encrypt(text) }.getOrNull() ?: return
        store.edit {
            it[draftKey(draftNamespace(it), characterId)] = encoded
        }
    }

    suspend fun clearDraftLetter(characterId: String) {
        store.edit {
            it.remove(draftKey(draftNamespace(it), characterId))
        }
    }

    /** Wipe every draft (all accounts + legacy keys) on logout. */
    suspend fun clearAllDrafts() {
        store.edit { prefs ->
            prefs.asMap().keys
                .filter { it.name.startsWith("draft_letter_") }
                .forEach { prefs.remove(it) }
        }
    }

    private fun draftKey(namespace: String, characterId: String) =
        stringPreferencesKey("draft_letter_" + namespace + "_" + characterId)

    /**
     * Date (yyyy-MM-dd) of the last automatic update check that got a
     * parseable answer. The auto check pops at most once a day; a
     * failed attempt records nothing so it retries on the next Home
     * visit. Null = never auto-checked.
     */
    val lastAutoUpdateCheckDate: Flow<String?> = store.data.map { prefs ->
        prefs[KEY_LAST_AUTO_UPDATE_CHECK_DATE]
    }

    suspend fun saveLastAutoUpdateCheckDate(date: String) {
        store.edit { it[KEY_LAST_AUTO_UPDATE_CHECK_DATE] = date }
    }

    suspend fun saveLanguage(code: String) {
        val normalized = if (code == LANGUAGE_EN) LANGUAGE_EN else LANGUAGE_DEFAULT
        store.edit { it[KEY_LANGUAGE] = normalized }
    }

    /** Returns the stored device id, generating + persisting one on first run. */
    suspend fun getOrCreateDeviceId(): String = deviceIdMutex.withLock {
        // Serialised: concurrent first-launch callers used to each
        // generate a different UUID, so the token ended up bound to
        // one id while another id stayed stored — registration then
        // failed with device_mismatch.
        val existing = store.data.map { it[KEY_DEVICE_ID] }.first()
        if (!existing.isNullOrBlank()) return@withLock existing
        val created = UUID.randomUUID().toString()
        store.edit { it[KEY_DEVICE_ID] = created }
        created
    }

    suspend fun saveToken(token: String?) {
        tokenStore.saveToken(token)
        _token.value = token
    }

    /**
     * One-time migration (0.2.2, audit H5): a token written by an
     * older version into plaintext DataStore is moved into encrypted
     * storage and deleted from DataStore. Runs once at app start
     * (PenpalApp.onCreate), before any repository call reads the
     * token. Safe to call again: when encrypted storage already
     * holds a token the legacy value is stale and only deleted, and
     * when there is no legacy value it is a no-op.
     */
    suspend fun migrateLegacyToken() {
        val legacy = store.data.map { it[KEY_TOKEN] }.first()
        if (!legacy.isNullOrBlank() && tokenStore.getToken().isNullOrBlank()) {
            tokenStore.saveToken(legacy)
            _token.value = legacy
        }
        if (legacy != null) {
            store.edit { it.remove(KEY_TOKEN) }
        }
    }

    suspend fun saveAccountEmail(email: String?) {
        store.edit { prefs ->
            if (email == null) prefs.remove(KEY_ACCOUNT_EMAIL) else prefs[KEY_ACCOUNT_EMAIL] = email
        }
    }

    suspend fun saveEmailVerified(verified: Boolean) {
        store.edit { it[KEY_EMAIL_VERIFIED] = verified }
    }

    suspend fun saveDisplayName(name: String?) {
        store.edit { prefs ->
            if (name == null) prefs.remove(KEY_DISPLAY_NAME) else prefs[KEY_DISPLAY_NAME] = name
        }
    }

    suspend fun setAnonymousRetired(retired: Boolean) {
        store.edit { it[KEY_ANONYMOUS_RETIRED] = retired }
    }

    companion object {
        private val deviceIdMutex = Mutex()
        const val LANGUAGE_DEFAULT = "zh"
        const val LANGUAGE_EN = "en"
        private val KEY_DEVICE_ID = stringPreferencesKey("device_id")
        private val KEY_TOKEN = stringPreferencesKey("auth_token")
        private val KEY_ACCOUNT_EMAIL = stringPreferencesKey("account_email")
        private val KEY_EMAIL_VERIFIED = booleanPreferencesKey("email_verified")
        private val KEY_DISPLAY_NAME = stringPreferencesKey("display_name")
        private val KEY_ANONYMOUS_RETIRED = booleanPreferencesKey("anonymous_retired")
        private val KEY_LANGUAGE = stringPreferencesKey("language")
        private val KEY_LAST_AUTO_UPDATE_CHECK_DATE =
            stringPreferencesKey("last_auto_update_check_date")
        private val KEY_CHARACTER_FONTS = booleanPreferencesKey("character_fonts_enabled")
        private val KEY_REDUCE_MOTION = booleanPreferencesKey("reduce_motion")
        private val KEY_VERIFY_BANNER_DISMISSED_FOR =
            stringPreferencesKey("verify_banner_dismissed_for")
    }
}
