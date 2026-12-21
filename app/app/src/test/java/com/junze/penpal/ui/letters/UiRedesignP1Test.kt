package com.junze.penpal.ui.letters

import com.junze.penpal.data.api.CharacterDto
import com.junze.penpal.data.api.LetterDto
import com.junze.penpal.ui.theme.CharacterFontGroup
import com.junze.penpal.ui.theme.characterFontGroup
import com.junze.penpal.ui.theme.containsCjk
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Slowfriend UI P1 pure logic: posting-animation shots + post boxes,
 * newspaper grouping, photo layers, salutation detection and the
 * per-character font mapping (plan §5/§6/§7).
 */
class UiRedesignP1Test {

    // ---- Posting animation: 6 shots, ~3.2s ----

    @Test
    fun postShots_coverSixShotsIn3200ms() {
        assertEquals(3200, POST_ANIMATION_MS)
        assertEquals(POST_ANIMATION_MS, POST_SHOT_ENDS_MS.last())
        assertEquals(1, postShotAt(0))
        assertEquals(1, postShotAt(399))
        assertEquals(2, postShotAt(400))
        assertEquals(3, postShotAt(1100))
        assertEquals(4, postShotAt(1700))
        assertEquals(5, postShotAt(2300))
        assertEquals(6, postShotAt(2900))
        assertEquals(6, postShotAt(3199))
        assertEquals(6, postShotAt(9999))
        assertEquals(300, POST_REDUCE_MOTION_MS)
    }

    @Test
    fun postBoxKind_matchesRecipientCountry() {
        assertEquals(PostBoxKind.US, postBoxKindForCharacter("US01"))
        assertEquals(PostBoxKind.UK, postBoxKindForCharacter("UK02"))
        assertEquals(PostBoxKind.CA, postBoxKindForCharacter("CA03"))
        assertEquals(PostBoxKind.AU, postBoxKindForCharacter("AU01"))
        assertEquals(PostBoxKind.SG, postBoxKindForCharacter("SG02"))
        assertEquals(PostBoxKind.TW, postBoxKindForCharacter("TW01"))
        assertEquals(PostBoxKind.HK, postBoxKindForCharacter("HK01"))
        assertEquals(PostBoxKind.ARI, postBoxKindForCharacter("AI01"))
    }

    // ---- Newspaper grouping ----

    private fun character(id: String) = CharacterDto(id = id, name = id)

    @Test
    fun newspaperGroups_sectionsInPrintOrder_archiveOrderInside() {
        val cast = CHARACTER_ARCHIVE_ORDER.map { character(it) }
        val grouped = groupCharactersForNewspaper(cast)
        assertEquals(
            listOf(
                PenPalSection.US, PenPalSection.UK, PenPalSection.CA,
                PenPalSection.AU, PenPalSection.SG, PenPalSection.TW_HK,
                PenPalSection.DIGITAL
            ),
            grouped.map { it.first }
        )
        assertEquals(21, grouped.sumOf { it.second.size })
        // Taiwan + Hong Kong share one section, archive order kept.
        assertEquals(
            listOf("TW01", "TW02", "HK01"),
            grouped.first { it.first == PenPalSection.TW_HK }.second.map { it.id }
        )
        assertEquals(
            listOf("AI01"),
            grouped.first { it.first == PenPalSection.DIGITAL }.second.map { it.id }
        )
    }

    @Test
    fun newspaperGroups_emptySectionsOmitted() {
        val grouped = groupCharactersForNewspaper(listOf(character("US01")))
        assertEquals(listOf(PenPalSection.US), grouped.map { it.first })
    }

    // ---- Photo layers: 2nd / 5th / 9th reply ----

    @Test
    fun photoLayers_unlockAtSecondFifthNinthReply() {
        assertFalse(photoLayerUnlocked(0, 0, isAiPersona = false))
        assertFalse(photoLayerUnlocked(1, 0, isAiPersona = false))
        assertTrue(photoLayerUnlocked(2, 0, isAiPersona = false))
        assertFalse(photoLayerUnlocked(4, 1, isAiPersona = false))
        assertTrue(photoLayerUnlocked(5, 1, isAiPersona = false))
        assertFalse(photoLayerUnlocked(8, 2, isAiPersona = false))
        assertTrue(photoLayerUnlocked(9, 2, isAiPersona = false))
        // Ari's abstract images are not life photos: always visible.
        assertTrue(photoLayerUnlocked(0, 0, isAiPersona = true))
    }

    @Test
    fun deliveredReplyCount_ignoresInTransitAndOwnLetters() {
        fun letter(id: Int, direction: String, status: String?) = LetterDto(
            id = id, characterId = "US01", direction = direction,
            text = "x", status = status
        )
        val thread = listOf(
            letter(1, "user", "delivered"),
            letter(2, "ai", "delivered"),
            letter(3, "user", "in_transit"),
            letter(4, "ai", "in_transit"),
            letter(5, "ai", null)
        )
        assertEquals(2, deliveredReplyCount(thread))
    }

    // ---- Salutation detection (character hand vs body serif) ----

    @Test
    fun salutation_shortOpeningLineOnly() {
        assertTrue(isSalutationParagraph("Dear Xiaohui,"))
        assertTrue(isSalutationParagraph("亲爱的晓辉："))
        assertFalse(isSalutationParagraph("The library was quiet today. I thought of you."))
        assertFalse(isSalutationParagraph("今天图书馆很安静，我想起了你。"))
        assertFalse(isSalutationParagraph(""))
        assertFalse(isSalutationParagraph("x".repeat(41) + ":"))
    }

    // ---- Font mapping (plan §7.2) ----

    @Test
    fun fontGroups_matchPlanMapping() {
        // A Caveat / B Patrick Hand / C EB Garamond / D Kalam / Ari typewriter
        assertEquals(CharacterFontGroup.WARM, characterFontGroup("US03"))
        assertEquals(CharacterFontGroup.WARM, characterFontGroup("SG02"))
        assertEquals(CharacterFontGroup.NEAT, characterFontGroup("US02"))
        assertEquals(CharacterFontGroup.NEAT, characterFontGroup("HK01"))
        assertEquals(CharacterFontGroup.CLASSIC, characterFontGroup("US01"))
        assertEquals(CharacterFontGroup.CLASSIC, characterFontGroup("UK01"))
        assertEquals(CharacterFontGroup.CASUAL, characterFontGroup("US06"))
        assertEquals(CharacterFontGroup.CASUAL, characterFontGroup("SG01"))
        assertEquals(CharacterFontGroup.TYPEWRITER, characterFontGroup("AI01"))
        // Every one of the 21 maps somewhere.
        CHARACTER_ARCHIVE_ORDER.forEach { characterFontGroup(it) }
    }

    @Test
    fun containsCjk_detectsChineseScript() {
        assertTrue(containsCjk("陳怡君"))
        assertTrue(containsCjk("Mei-Lin Tan（陈美玲）"))
        assertFalse(containsCjk("Margaret Ellis"))
    }
}
