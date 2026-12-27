package com.junze.penpal.ui.letters

import com.junze.penpal.data.api.CharacterDto
import com.junze.penpal.data.api.CharacterPhotoDto
import com.junze.penpal.data.api.UnlocksDto
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Locked characters on the pen-pals page (unlockHintFor /
 * sortCharactersForDating / canWriteToCharacter in LettersScreen.kt).
 *
 * P2 unlock rules mirror the backend: points tiers cover all 15
 * locked pen pals (100 / 300 / 400 … 1600), referrals accelerate
 * the queue, members may open any pen pal early by choice and
 * premium has everyone open. Nobody is "coming soon" any more.
 */
class CharacterUnlockTest {

    private fun unlocks(
        points: Int? = 0,
        referralCount: Int? = 0,
        pointsUnlocks: Int? = 0,
        referralUnlocks: Int? = 0,
        entitledCharacterIds: List<String>? = null,
        thresholds: Map<String, List<Int>>? = null,
        canChooseOpen: Boolean? = null
    ) = UnlocksDto(
        points = points,
        referralCount = referralCount,
        pointsUnlocks = pointsUnlocks,
        referralUnlocks = referralUnlocks,
        entitledCharacterIds = entitledCharacterIds,
        thresholds = thresholds,
        canChooseOpen = canChooseOpen
    )

    private fun character(id: String, unlocked: Boolean) =
        CharacterDto(id = id, name = id, unlocked = unlocked)

    // ---- unlockHintFor: next in line shows the nearer path ----

    @Test
    fun nextInLine_referralNearer_showsReferralProgress() {
        // 95 points (5 to 100) vs 0 referrals (1 to the first invite):
        // the invite is nearer, so the copy says so.
        val hint = unlockHintFor("US02", unlocks(points = 95, referralCount = 0))
        assertEquals(UnlockHint(UnlockHintKind.REFERRALS, 1), hint)
    }

    @Test
    fun nextInLine_pointsNearer_showsPointsProgress() {
        // 99 points (1 to 100) vs 5 referrals (5 to 10 invites).
        val hint = unlockHintFor("US02", unlocks(points = 99, referralCount = 5))
        assertEquals(UnlockHint(UnlockHintKind.POINTS, 1), hint)
    }

    @Test
    fun nextInLine_tie_goesToPoints() {
        // 99 points (1 to go) and 0 referrals (1 to go): tie -> points.
        val hint = unlockHintFor("US02", unlocks(points = 99, referralCount = 0))
        assertEquals(UnlockHint(UnlockHintKind.POINTS, 1), hint)
    }

    @Test
    fun nextInLine_pointsPathContinuesPast300() {
        // P2: 350 points is 50 short of the 400 tier (US04 next);
        // the referral path (1 invite) is nearer.
        val hint = unlockHintFor(
            "US04",
            unlocks(points = 350, referralCount = 0, pointsUnlocks = 2, referralUnlocks = 0)
        )
        assertEquals(UnlockHint(UnlockHintKind.REFERRALS, 1), hint)
        // With referrals exhausted, points progress shows instead.
        val pointsHint = unlockHintFor(
            "US04",
            unlocks(points = 350, referralCount = 60, pointsUnlocks = 2, referralUnlocks = 5)
        )
        // entitled = 7, so US04 is behind the queue head: threshold line.
        assertEquals(UnlockHint(UnlockHintKind.QUEUE, 400), pointsHint)
    }

    @Test
    fun nextInLine_showsPointsRemainingToNextTier() {
        // US04 is next (US02+US03 entitled); 350 points is 50 short
        // of the 400 tier, referrals are exhausted.
        val hint = unlockHintFor(
            "US04",
            unlocks(
                points = 350,
                referralCount = 60,
                entitledCharacterIds = listOf("US02", "US03")
            )
        )
        assertEquals(UnlockHint(UnlockHintKind.POINTS, 50), hint)
    }

    @Test
    fun nextInLine_serverThresholdsAreRespected() {
        // Custom thresholds from GET /unlocks (not the defaults).
        val hint = unlockHintFor(
            "US02",
            unlocks(
                points = 40,
                referralCount = 9,
                thresholds = mapOf(
                    "points" to listOf(50),
                    "referrals" to listOf(10)
                )
            )
        )
        // Points need 10 more, referrals need 1 more -> referrals.
        assertEquals(UnlockHint(UnlockHintKind.REFERRALS, 1), hint)
    }

    // ---- unlockHintFor: queue + coming soon ----

    @Test
    fun furtherBack_showsPointsThreshold() {
        // One unlock granted (US02): US04 opens at the 400 tier,
        // US05 at 500 — the threshold, not a queue count.
        val u = unlocks(pointsUnlocks = 1, referralUnlocks = 0)
        assertEquals(UnlockHint(UnlockHintKind.QUEUE, 400), unlockHintFor("US04", u))
        assertEquals(UnlockHint(UnlockHintKind.QUEUE, 500), unlockHintFor("US05", u))
    }

    @Test
    fun queueThreshold_prefersEntitledIdsOverCounts() {
        val u = unlocks(entitledCharacterIds = listOf("US02"))
        assertEquals(UnlockHint(UnlockHintKind.QUEUE, 400), unlockHintFor("US04", u))
    }

    @Test
    fun tailOfQueue_hasExplicitPointsPath() {
        // P2: CA02–HK01 (the old "coming soon" eight) each have a
        // points threshold; HK01 is last at 1600.
        val u = unlocks(points = 0, referralCount = 0)
        assertEquals(UnlockHint(UnlockHintKind.QUEUE, 900), unlockHintFor("CA02", u))
        assertEquals(UnlockHint(UnlockHintKind.QUEUE, 1600), unlockHintFor("HK01", u))
        assertEquals(15, MAX_EARNABLE_UNLOCKS)
        assertEquals(15, DEFAULT_POINTS_THRESHOLDS.size)
    }

    @Test
    fun member_canOpenEarlyByChoice() {
        val u = unlocks(points = 0, referralCount = 0, canChooseOpen = true)
        assertEquals(UnlockHint(UnlockHintKind.MEMBER), unlockHintFor("HK01", u))
        // Per-character backend flag wins even without unlocks data.
        assertEquals(
            UnlockHint(UnlockHintKind.MEMBER),
            unlockHintFor("HK01", null, canOpenNow = true)
        )
    }

    @Test
    fun noUnlocksData_showsThresholdNotInventedProgress() {
        // GET /unlocks failed / never loaded: show the tier that
        // opens them, never invented remaining progress.
        assertEquals(UnlockHint(UnlockHintKind.QUEUE, 100), unlockHintFor("US02", null))
        assertEquals(UnlockHint(UnlockHintKind.QUEUE, 800), unlockHintFor("UK03", null))
    }

    @Test
    fun unknownId_comingSoon() {
        val u = unlocks()
        assertEquals(UnlockHint(UnlockHintKind.COMING_SOON), unlockHintFor("XX99", u))
        assertEquals(UnlockHint(UnlockHintKind.COMING_SOON), unlockHintFor("US01", u))
    }

    // ---- sortCharactersForDating: archive order, locked included ----

    @Test
    fun datingOrder_isArchiveOrderRegardlessOfLock() {
        val shuffled = listOf(
            character("HK01", unlocked = false),
            character("AI01", unlocked = true),
            character("US02", unlocked = false),
            character("UK01", unlocked = true),
            character("US01", unlocked = true),
            character("UK03", unlocked = false)
        )
        val sorted = sortCharactersForDating(shuffled)
        // Archive order (not alphabetical: AI01/Ari is last).
        assertEquals(
            listOf("US01", "US02", "UK01", "UK03", "HK01", "AI01"),
            sorted.map { it.id }
        )
        // Locked characters stay in the list (they are not filtered out).
        assertEquals(6, sorted.size)
    }

    @Test
    fun datingOrder_isStableAsCharactersUnlock() {
        // Unlocking US02 must not reshuffle the list: same ids, same order.
        val before = sortCharactersForDating(
            listOf(character("US02", false), character("US01", true), character("US03", false))
        ).map { it.id }
        val after = sortCharactersForDating(
            listOf(character("US02", true), character("US01", true), character("US03", false))
        ).map { it.id }
        assertEquals(before, after)
        assertEquals(listOf("US01", "US02", "US03"), after)
    }

    // ---- Ari (AI01): AI persona badge logic, single photo, no age ----

    @Test
    fun ari_isAiPersona_humansAreNot() {
        val ari = CharacterDto(id = "AI01", name = "Ari", age = null, isAiPersona = true)
        assertTrue(ari.isAiPersonaCharacter)
        assertFalse(character("US01", unlocked = true).isAiPersonaCharacter)
    }

    @Test
    fun photoSlots_receivedOnly_noPlaceholders() {
        // Unreceived layers never render: no placeholder slots, no
        // countdown — the album section simply does not exist yet.
        val placeholder = CharacterPhotoDto(photoUrl = null, isPlaceholder = true)
        val ari = CharacterDto(
            id = "AI01", name = "Ari", isAiPersona = true,
            photos = listOf(placeholder, placeholder, placeholder)
        )
        assertEquals(0, ari.photoSlots().size)
        val ariNoPhotos = CharacterDto(id = "AI01", name = "Ari", isAiPersona = true)
        assertEquals(0, ariNoPhotos.photoSlots().size)
        assertEquals(0, character("US01", unlocked = true).photoSlots().size)
        // A received photo shows.
        val received = CharacterDto(
            id = "US01", name = "US01",
            photoLayers = listOf(
                CharacterPhotoDto(
                    photoId = "US01:life1", opened = true,
                    photoUrl = "/static/photos/US01/life1.jpg?exp=1&sig=s"
                ),
                CharacterPhotoDto(photoId = "US01:life2", opened = false)
            )
        )
        assertEquals(1, received.photoSlots().size)
    }

    @Test
    fun ari_genderNone_showsNothing() {
        assertEquals(null, displayGender("none"))
        assertEquals(null, displayGender(null))
    }

    // ---- canWriteToCharacter: both gates must pass ----

    @Test
    fun writeEntry_unlockedAndRegistered_open() {
        assertTrue(canWriteToCharacter(character("US01", true), isRegistered = true))
    }

    @Test
    fun writeEntry_lockedAndRegistered_shut() {
        assertFalse(canWriteToCharacter(character("US02", false), isRegistered = true))
    }

    @Test
    fun writeEntry_unlockedButAnonymous_shut() {
        assertFalse(canWriteToCharacter(character("US01", true), isRegistered = false))
    }

    @Test
    fun writeEntry_lockedAndAnonymous_shut() {
        assertFalse(canWriteToCharacter(character("US02", false), isRegistered = false))
    }

    // ---- monthly issue: canWrite (server gate) wins over unlocked ----

    @Test
    fun writeEntry_currentIssueNotUnlocked_open() {
        val c = CharacterDto(
            id = "US02", name = "US02", unlocked = false,
            issueStatus = "current", canWrite = true)
        assertTrue(canWriteToCharacter(c, isRegistered = true))
    }

    @Test
    fun writeEntry_archiveNotRedeemed_shut() {
        val c = CharacterDto(
            id = "US02", name = "US02", unlocked = false,
            issueStatus = "archive", canWrite = false)
        assertFalse(canWriteToCharacter(c, isRegistered = true))
    }

    @Test
    fun writeEntry_communicatedArchive_open() {
        val c = CharacterDto(
            id = "US02", name = "US02", unlocked = false,
            issueStatus = "archive", communicated = true, canWrite = true)
        assertTrue(canWriteToCharacter(c, isRegistered = true))
    }
}
