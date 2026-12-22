package com.junze.penpal.data.update

import java.io.File
import java.security.MessageDigest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Pure update logic (VersionInfo.kt): version comparison, version.json
 * parsing, auto-check gating, dialog buttons, APK verification.
 *
 * These run on the JVM (no Android framework): the network fetch,
 * DownloadManager and installer are not covered here — they need a
 * device/emulator and are verified by build + manual testing.
 */
class VersionInfoTest {

    // A real 64-hex SHA-256 (the parser requires one since 0.2.2, M12).
    private val testSha256 = "0123456789abcdef".repeat(4)

    private fun validJson(
        versionCode: Int = 2,
        mandatory: Boolean = false,
        sha256: String = testSha256,
        changelog: String = "修复了一些问题",
        changelogEn: String = "Fixed some issues"
    ): String = """
        {
          "versionCode": $versionCode,
          "versionName": "0.2.0",
          "apkUrl": "https://example.com/penpal-0.2.0.apk",
          "apkSize": 1234567,
          "apkSha256": "$sha256",
          "changelog": "$changelog",
          "changelogEn": "$changelogEn",
          "mandatory": $mandatory
        }
    """.trimIndent()

    private fun info(versionCode: Int = 2) = parseVersionJson(validJson(versionCode))!!

    // ---- Version comparison: only strictly newer prompts ----

    @Test
    fun newerVersionCode_prompts() {
        assertTrue(isUpdateAvailable(1, info(2)))
    }

    @Test
    fun equalVersionCode_doesNotPrompt() {
        assertFalse(isUpdateAvailable(2, info(2)))
    }

    @Test
    fun olderVersionCode_doesNotPrompt() {
        assertFalse(isUpdateAvailable(3, info(2)))
    }

    @Test
    fun nullInfo_doesNotPrompt() {
        assertFalse(isUpdateAvailable(1, null))
    }

    // ---- Parsing: valid input ----

    @Test
    fun validJson_parsesAllFields() {
        val parsed = parseVersionJson(validJson(versionCode = 5, mandatory = true))!!
        assertEquals(5, parsed.versionCode)
        assertEquals("0.2.0", parsed.versionName)
        assertEquals("https://example.com/penpal-0.2.0.apk", parsed.apkUrl)
        assertEquals(1234567L, parsed.apkSize)
        assertEquals(testSha256, parsed.apkSha256)
        assertEquals("修复了一些问题", parsed.changelog)
        assertEquals("Fixed some issues", parsed.changelogEn)
        assertTrue(parsed.mandatory)
    }

    @Test
    fun missingMandatory_defaultsFalse() {
        val json = validJson().replace(Regex(",\\s*\"mandatory\": false"), "")
        assertFalse(parseVersionJson(json)!!.mandatory)
    }

    // Audit M12: apkSha256 is mandatory since 0.2.2 — an empty,
    // missing or malformed hash rejects the whole manifest, so the
    // hash check can no longer be skipped by leaving the field blank.
    @Test
    fun emptySha256_returnsNull() {
        assertNull(parseVersionJson(validJson(sha256 = "")))
    }

    @Test
    fun missingSha256_returnsNull() {
        val json = validJson().replace(Regex("\"apkSha256\": \"[0-9a-f]+\",\\s*"), "")
        assertNull(parseVersionJson(json))
    }

    @Test
    fun malformedSha256_returnsNull() {
        assertNull(parseVersionJson(validJson(sha256 = "abc123")))
        assertNull(parseVersionJson(validJson(sha256 = "z".repeat(64))))
        assertNull(parseVersionJson(validJson(sha256 = "0".repeat(63))))
    }

    @Test
    fun missingChangelog_defaultsEmpty() {
        val json = validJson()
            .replace(Regex(",\\s*\"changelog\": \"[^\"]*\""), "")
            .replace(Regex(",\\s*\"changelogEn\": \"[^\"]*\""), "")
        val parsed = parseVersionJson(json)!!
        assertEquals("", parsed.changelog)
        assertEquals("", parsed.changelogEn)
    }

    // ---- Parsing: malformed input never throws, returns null ----

    @Test
    fun illegalJson_returnsNull() {
        assertNull(parseVersionJson("{not json"))
        assertNull(parseVersionJson(""))
        assertNull(parseVersionJson(null))
        assertNull(parseVersionJson("[]"))
    }

    @Test
    fun missingRequiredField_returnsNull() {
        assertNull(parseVersionJson(validJson().replace(Regex("\"versionCode\": 2,"), "")))
        assertNull(
            parseVersionJson(
                validJson().replace(
                    Regex("\"apkUrl\": \"https://example.com/penpal-0.2.0.apk\","),
                    ""
                )
            )
        )
        assertNull(parseVersionJson(validJson().replace(Regex("\"apkSize\": 1234567,"), "")))
    }

    @Test
    fun wrongType_returnsNull() {
        // Gson coerces numeric strings ("2" -> 2), so wrong types here
        // mean values it cannot coerce at all: objects / arrays.
        assertNull(parseVersionJson(validJson().replace("\"versionCode\": 2", "\"versionCode\": {}")))
        assertNull(
            parseVersionJson(
                validJson().replace("\"apkSize\": 1234567", "\"apkSize\": []")
            )
        )
        assertNull(parseVersionJson(validJson().replace("\"versionName\": \"0.2.0\"", "\"versionName\": {}")))
    }

    @Test
    fun wrongTypeMandatory_toleratedAsFalse() {
        // `mandatory` is optional: an unusable value just means
        // "not mandatory", it must not kill the whole parse.
        val parsed = parseVersionJson(
            validJson().replace("\"mandatory\": false", "\"mandatory\": []")
        )!!
        assertFalse(parsed.mandatory)
    }

    @Test
    fun nonPositiveVersionCodeOrSize_returnsNull() {
        assertNull(parseVersionJson(validJson(versionCode = 0)))
        assertNull(parseVersionJson(validJson(versionCode = -1)))
        assertNull(parseVersionJson(validJson().replace("\"apkSize\": 1234567", "\"apkSize\": 0")))
    }

    @Test
    fun nonHttpApkUrl_returnsNull() {
        assertNull(
            parseVersionJson(
                validJson().replace(
                    "https://example.com/penpal-0.2.0.apk",
                    "ftp://example.com/penpal.apk"
                )
            )
        )
    }

    @Test
    fun httpApkUrl_returnsNull() {
        // Audit M12: downloads only over https — an http URL rejects
        // the whole manifest, even though the host is the same.
        assertNull(
            parseVersionJson(
                validJson().replace(
                    "https://example.com/penpal-0.2.0.apk",
                    "http://example.com/penpal-0.2.0.apk"
                )
            )
        )
    }

    // ---- Changelog language selection ----

    @Test
    fun changelog_englishUsesEnglishText() {
        assertEquals("Fixed some issues", info().changelogFor(true))
    }

    @Test
    fun changelog_chineseUsesChineseText() {
        assertEquals("修复了一些问题", info().changelogFor(false))
    }

    @Test
    fun changelog_blankEnglishFallsBackToChinese() {
        val parsed = parseVersionJson(validJson(changelogEn = ""))!!
        assertEquals("修复了一些问题", parsed.changelogFor(true))
    }

    // ---- Dialog buttons: mandatory has only "Update now" ----

    @Test
    fun mandatoryDialog_onlyUpdateNow() {
        assertEquals(
            listOf(UpdateDialogAction.UPDATE_NOW),
            updateDialogActions(true)
        )
    }

    @Test
    fun optionalDialog_updateNowAndLater() {
        assertEquals(
            listOf(UpdateDialogAction.UPDATE_NOW, UpdateDialogAction.LATER),
            updateDialogActions(false)
        )
    }

    // ---- Auto-check gating: at most one popup a day ----

    @Test
    fun autoCheck_sameDaySkipped_otherDayAllowed() {
        assertFalse(shouldAutoCheckToday("2026-12-03", "2026-12-03"))
        assertTrue(shouldAutoCheckToday("2026-12-02", "2026-12-03"))
        assertTrue(shouldAutoCheckToday(null, "2026-12-03"))
    }

    // ---- APK verification ----

    private fun tempFileWith(content: ByteArray): File {
        val file = File.createTempFile("penpal-update-test", ".apk")
        file.deleteOnExit()
        file.writeBytes(content)
        return file
    }

    private fun sha256Hex(bytes: ByteArray): String =
        MessageDigest.getInstance("SHA-256").digest(bytes)
            .joinToString("") { "%02x".format(it) }

    @Test
    fun verifyApk_sizeAndHashMatch_passes() {
        val bytes = "fake apk bytes".toByteArray()
        val file = tempFileWith(bytes)
        assertTrue(verifyDownloadedApk(file, bytes.size.toLong(), sha256Hex(bytes)))
    }

    @Test
    fun verifyApk_sizeMismatch_fails() {
        val bytes = "fake apk bytes".toByteArray()
        val file = tempFileWith(bytes)
        assertFalse(verifyDownloadedApk(file, bytes.size + 1L, sha256Hex(bytes)))
    }

    @Test
    fun verifyApk_hashMismatch_fails() {
        val bytes = "fake apk bytes".toByteArray()
        val file = tempFileWith(bytes)
        assertFalse(verifyDownloadedApk(file, bytes.size.toLong(), "0".repeat(64)))
    }

    @Test
    fun verifyApk_emptyHash_fails() {
        // Audit M12: a blank expected hash fails outright — there is
        // no "size only" path any more, even for a correct size.
        val bytes = "fake apk bytes".toByteArray()
        val file = tempFileWith(bytes)
        assertFalse(verifyDownloadedApk(file, bytes.size.toLong(), ""))
        assertFalse(verifyDownloadedApk(file, bytes.size.toLong(), "   "))
    }

    @Test
    fun verifyApk_missingFile_fails() {
        assertFalse(
            verifyDownloadedApk(File("/nonexistent/penpal.apk"), 10L, testSha256)
        )
    }
}
