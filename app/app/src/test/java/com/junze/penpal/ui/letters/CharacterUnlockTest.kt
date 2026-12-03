package com.junze.penpal.ui.letters

import com.junze.penpal.data.api.CharacterDto
import com.junze.penpal.data.api.UnlocksDto
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Locked characters on the dating page (unlockHintFor /
 * sortCharactersForDating / canWriteToCharacter in LettersScreen.kt).
 *
 * Unlock rules mirror the backend (characters.py UNLOCK_ORDER,
 * database.evaluate_unlocks): entitlement = points unlocks
 * (100 -> 1, 300 -> another 1) + referral unlocks (1 / 10 / 30 /
 * 40 / 50 referrals -> 1..5), so at most P06–P12 can ever be
 * earned; P13–P20 have no unlock path and are always "coming soon".
 */
class CharacterUnlockTest {

    private fun unlocks(
        points: Int? = 0,
        referralCount: Int? = 0,
        pointsUnlocks: Int? = 0,
        referralUnlocks: Int? = 0,
        entitledCharacterIds: List<String>? = null,
        thresholds: Map<String, List<Int>>? = null
    ) = UnlocksDto(
        points = points,
        referralCount = referralCount,
        pointsUnlocks = pointsUnlocks,
        referralUnlocks = referralUnlocks,
        entitledCharacterIds = entitledCharacterIds,
        thresholds = thresholds
    )

    private fun character(id: String, unlocked: Boolean) =
        CharacterDto(id = id, name = id, unlocked = unlocked)

    // ---- unlockHintFor: next in line shows the nearer path ----

    @Test
    fun nextInLine_referralNearer_showsReferralProgress() {
        // 95 points (5 to 100) vs 0 referrals (1 to the first invite):
        // the invite is nearer, so the copy says so.
        val hint = unlockHintFor("P06", unlocks(points = 95, referralCount = 0))
        assertEquals(UnlockHint(UnlockHintKind.REFERRALS, 1), hint)
    }

    @Test
    fun nextInLine_pointsNearer_showsPointsProgress() {
        // 99 points (1 to 100) vs 5 referrals (5 to 10 invites).
        val hint = unlockHintFor("P06", unlocks(points = 99, referralCount = 5))
        assertEquals(UnlockHint(UnlockHintKind.POINTS, 1), hint)
    }

    @Test
    fun nextInLine_tie_goesToPoints() {
        // 99 points (1 to go) and 0 referrals (1 to go): tie -> points.
        val hint = unlockHintFor("P06", unlocks(points = 99, referralCount = 0))
        assertEquals(UnlockHint(UnlockHintKind.POINTS, 1), hint)
    }

    @Test
    fun nextInLine_pointsPathExhausted_showsReferrals() {
        // 350 points: both points thresholds passed, so only the
        // referral path can grant the next unlock (P08, entitled = 2).
        val hint = unlockHintFor(
            "P08",
            unlocks(points = 350, referralCount = 0, pointsUnlocks = 2, referralUnlocks = 0)
        )
        assertEquals(UnlockHint(UnlockHintKind.REFERRALS, 1), hint)
    }

    @Test
    fun nextInLine_bothPathsExhausted_comingSoon() {
        // Entitled ids say P06+P07 are granted, but points (350) and
        // referrals (60) are past every threshold: no progress to show.
        val hint = unlockHintFor(
            "P08",
            unlocks(
                points = 350,
                referralCount = 60,
                entitledCharacterIds = listOf("P06", "P07")
            )
        )
        assertEquals(UnlockHint(UnlockHintKind.COMING_SOON), hint)
    }

    @Test
    fun nextInLine_serverThresholdsAreRespected() {
        // Custom thresholds from GET /unlocks (not the defaults).
        val hint = unlockHintFor(
            "P06",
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
    fun furtherBack_showsQueuePosition() {
        // One unlock granted (P06): P07 is next, P08 is one behind it.
        val u = unlocks(pointsUnlocks = 1, referralUnlocks = 0)
        assertEquals(UnlockHint(UnlockHintKind.QUEUE, 1), unlockHintFor("P08", u))
        assertEquals(UnlockHint(UnlockHintKind.QUEUE, 2), unlockHintFor("P09", u))
    }

    @Test
    fun queuePosition_prefersEntitledIdsOverCounts() {
        // Entitled ids are the authority when present: one granted.
        val u = unlocks(entitledCharacterIds = listOf("P06"))
        assertEquals(UnlockHint(UnlockHintKind.QUEUE, 1), unlockHintFor("P08", u))
    }

    @Test
    fun p13ToP20_alwaysComingSoon() {
        // P13–P20 have no unlock path (max 7 earnable unlocks = P06–P12).
        val u = unlocks(points = 0, referralCount = 0)
        assertEquals(UnlockHint(UnlockHintKind.COMING_SOON), unlockHintFor("P13", u))
        assertEquals(UnlockHint(UnlockHintKind.COMING_SOON), unlockHintFor("P20", u))
        // Even with max progress, P13 stays "coming soon".
        val maxed = unlocks(
            points = 999,
            referralCount = 999,
            pointsUnlocks = 2,
            referralUnlocks = 5
        )
        assertEquals(UnlockHint(UnlockHintKind.COMING_SOON), unlockHintFor("P13", maxed))
    }

    @Test
    fun noUnlocksData_comingSoon() {
        // GET /unlocks failed / never loaded: never invent progress.
        assertEquals(UnlockHint(UnlockHintKind.COMING_SOON), unlockHintFor("P06", null))
        assertEquals(UnlockHint(UnlockHintKind.COMING_SOON), unlockHintFor("P12", null))
    }

    @Test
    fun unknownId_comingSoon() {
        val u = unlocks()
        assertEquals(UnlockHint(UnlockHintKind.COMING_SOON), unlockHintFor("P99", u))
        assertEquals(UnlockHint(UnlockHintKind.COMING_SOON), unlockHintFor("P01", u))
    }

    // ---- sortCharactersForDating: P01–P20 order, locked included ----

    @Test
    fun datingOrder_isP01ToP20RegardlessOfLock() {
        val shuffled = listOf(
            character("P20", unlocked = false),
            character("P06", unlocked = false),
            character("P02", unlocked = true),
            character("P01", unlocked = true),
            character("P12", unlocked = false)
        )
        val sorted = sortCharactersForDating(shuffled)
        assertEquals(
            listOf("P01", "P02", "P06", "P12", "P20"),
            sorted.map { it.id }
        )
        // Locked characters stay in the list (they are not filtered out).
        assertEquals(5, sorted.size)
    }

    @Test
    fun datingOrder_isStableAsCharactersUnlock() {
        // Unlocking P06 must not reshuffle the list: same ids, same order.
        val before = sortCharactersForDating(
            listOf(character("P06", false), character("P05", true), character("P07", false))
        ).map { it.id }
        val after = sortCharactersForDating(
            listOf(character("P06", true), character("P05", true), character("P07", false))
        ).map { it.id }
        assertEquals(before, after)
        assertEquals(listOf("P05", "P06", "P07"), after)
    }

    // ---- canWriteToCharacter: both gates must pass ----

    @Test
    fun writeEntry_unlockedAndRegistered_open() {
        assertTrue(canWriteToCharacter(character("P01", true), isRegistered = true))
    }

    @Test
    fun writeEntry_lockedAndRegistered_shut() {
        assertFalse(canWriteToCharacter(character("P06", false), isRegistered = true))
    }

    @Test
    fun writeEntry_unlockedButAnonymous_shut() {
        assertFalse(canWriteToCharacter(character("P01", true), isRegistered = false))
    }

    @Test
    fun writeEntry_lockedAndAnonymous_shut() {
        assertFalse(canWriteToCharacter(character("P06", false), isRegistered = false))
    }
}
