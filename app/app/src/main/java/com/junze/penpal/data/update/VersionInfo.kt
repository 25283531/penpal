package com.junze.penpal.data.update

import com.google.gson.JsonParser
import java.io.File
import java.security.MessageDigest

/**
 * One release as published in version.json.
 *
 * Field names are the contract fixed by the coordinator (see the
 * version.json spec owned by the build worker): versionCode,
 * versionName, apkUrl, apkSize, apkSha256, changelog, changelogEn,
 * mandatory. [apkSha256] is null when the file leaves it empty —
 * size verification still applies, hash verification is skipped.
 */
data class VersionInfo(
    val versionCode: Int,
    val versionName: String,
    val apkUrl: String,
    val apkSize: Long,
    val apkSha256: String?,
    val changelog: String,
    val changelogEn: String,
    val mandatory: Boolean
) {
    /** Changelog in the app's current language (English falls back
     * to Chinese when the English text is blank). */
    fun changelogFor(isEnglish: Boolean): String =
        if (isEnglish && changelogEn.isNotBlank()) changelogEn else changelog
}

/**
 * Parses version.json. Never throws: any malformed input — illegal
 * JSON, missing fields, wrong types, an http(s)-less URL, a
 * non-positive versionCode — returns null so the caller can fail
 * silently (auto check) or show one generic message (manual check).
 */
fun parseVersionJson(json: String?): VersionInfo? {
    if (json.isNullOrBlank()) return null
    return try {
        val obj = JsonParser.parseString(json).asJsonObject
        val versionCode = obj.get("versionCode")?.takeIf { it.isJsonPrimitive }
            ?.asInt ?: return null
        val versionName = obj.get("versionName")?.takeIf { it.isJsonPrimitive }
            ?.asString?.takeIf { it.isNotBlank() } ?: return null
        val apkUrl = obj.get("apkUrl")?.takeIf { it.isJsonPrimitive }
            ?.asString?.takeIf { it.isNotBlank() } ?: return null
        if (!apkUrl.startsWith("http://") && !apkUrl.startsWith("https://")) return null
        if (versionCode <= 0) return null
        val apkSize = obj.get("apkSize")?.takeIf { it.isJsonPrimitive }
            ?.asLong ?: return null
        if (apkSize <= 0) return null
        val sha = obj.get("apkSha256")?.takeIf { it.isJsonPrimitive }
            ?.asString?.trim()?.lowercase()?.takeIf { it.isNotEmpty() }
        val changelog = obj.get("changelog")?.takeIf { it.isJsonPrimitive }
            ?.asString ?: ""
        val changelogEn = obj.get("changelogEn")?.takeIf { it.isJsonPrimitive }
            ?.asString ?: ""
        val mandatory = obj.get("mandatory")?.takeIf { it.isJsonPrimitive }
            ?.asBoolean ?: false
        VersionInfo(
            versionCode = versionCode,
            versionName = versionName,
            apkUrl = apkUrl,
            apkSize = apkSize,
            apkSha256 = sha,
            changelog = changelog,
            changelogEn = changelogEn,
            mandatory = mandatory
        )
    } catch (_: Exception) {
        null
    }
}

/** Only a strictly newer versionCode prompts the user. Equal or
 * older never prompts (e.g. a rolled-back / side-loaded build). */
fun isUpdateAvailable(currentVersionCode: Int, info: VersionInfo?): Boolean =
    info != null && info.versionCode > currentVersionCode

/** Buttons the update dialog shows. A mandatory update offers only
 * "Update now" — there is no "Later" and the dialog is not
 * cancellable (enforced in the composable, not just here). */
enum class UpdateDialogAction { UPDATE_NOW, LATER }

fun updateDialogActions(mandatory: Boolean): List<UpdateDialogAction> =
    if (mandatory) listOf(UpdateDialogAction.UPDATE_NOW)
    else listOf(UpdateDialogAction.UPDATE_NOW, UpdateDialogAction.LATER)

/**
 * Auto-check gate: at most one automatic popup per day. The stored
 * value is a yyyy-MM-dd date string (see SettingsStore). A null
 * stored date means "never auto-checked".
 */
fun shouldAutoCheckToday(lastAutoCheckDate: String?, today: String): Boolean =
    lastAutoCheckDate != today

/**
 * Verifies a downloaded APK before installing it: the file must
 * exist, its byte size must equal [expectedSize], and when
 * [expectedSha256] is non-null its SHA-256 hex must match. Returns
 * false (never throws) on any mismatch or I/O failure.
 */
fun verifyDownloadedApk(
    file: File,
    expectedSize: Long,
    expectedSha256: String?
): Boolean {
    return try {
        if (!file.isFile || file.length() != expectedSize) return false
        if (expectedSha256.isNullOrBlank()) return true
        val digest = MessageDigest.getInstance("SHA-256")
        file.inputStream().use { input ->
            val buffer = ByteArray(DEFAULT_BUFFER_SIZE)
            var read: Int
            while (input.read(buffer).also { read = it } != -1) {
                digest.update(buffer, 0, read)
            }
        }
        digest.digest().joinToString("") { "%02x".format(it) } ==
            expectedSha256.trim().lowercase()
    } catch (_: Exception) {
        false
    }
}
