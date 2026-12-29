package com.junze.penpal.ui.components

import com.junze.penpal.data.api.LetterDto
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.Locale

/** P0 envelope pure logic: country codes, stage mapping, in-transit
 * detection, postmark dates, and the no-fabricated-city region rule. */
class EnvelopeTest {

    private fun letter(direction: String, status: String?) = LetterDto(
        id = 1, characterId = "US01", direction = direction,
        text = "hi", status = status
    )

    @Test
    fun countryCodeFromCharacterId() {
        assertEquals("US", countryCodeForCharacterId("US01"))
        assertEquals("UK", countryCodeForCharacterId("UK02"))
        assertEquals("AI", countryCodeForCharacterId("AI01"))
        assertEquals("HK", stampCountryLabel("HK01"))
    }

    @Test
    fun stageFractionsFollowPlan() {
        assertEquals(0.10f, deliveryStageFraction("posted"))
        assertEquals(0.30f, deliveryStageFraction("collected"))
        assertEquals(0.55f, deliveryStageFraction("in_transit"))
        assertEquals(0.80f, deliveryStageFraction("out_for_delivery"))
        assertEquals(0.95f, deliveryStageFraction("replying"))
        assertEquals(1.0f, deliveryStageFraction("delivered"))
        assertEquals(0.10f, deliveryStageFraction(null))
    }

    @Test
    fun inTransitIsOnlyMyUnansweredLetter() {
        assertTrue(isInTransit(letter("user", "in_transit")))
        assertFalse(isInTransit(letter("user", "replied")))
        assertFalse(isInTransit(letter("ai", "delivered")))
        assertFalse(isInTransit(letter("ai", "in_transit")))
    }

    @Test
    fun postmarkDateFormatsOrBlank() {
        assertEquals("21 DEC 2026", postmarkDate("2026-12-21"))
        assertEquals("", postmarkDate(null))
        assertEquals("", postmarkDate("not-a-date"))
    }

    @Test
    fun userRegionIsCountryOnlyNeverInvented() {
        assertEquals("", userRegionLabel(null, Locale.ENGLISH))
        assertEquals("", userRegionLabel("", Locale.ENGLISH))
        assertEquals("", userRegionLabel("XX", Locale.ENGLISH))
        assertEquals("China", userRegionLabel("CN", Locale.ENGLISH))
    }

    @Test
    fun placeLabelLocalizesSnapshots() {
        val before = Locale.getDefault()
        try {
            Locale.setDefault(Locale.ENGLISH)
            // User province snapshot maps to English.
            assertEquals("Henan", localizedPlaceLabel("河南省"))
            assertEquals("Guangdong", localizedPlaceLabel("广东"))
            // Character side uses its localized city, not the
            // Chinese snapshot.
            assertEquals(
                "Denver, Colorado, USA",
                localizedPlaceLabel(
                    "美国科罗拉多州丹佛",
                    characterCity = "Denver, Colorado, USA"
                )
            )
            // Unmappable Chinese place renders blank, never leaks.
            assertEquals("", localizedPlaceLabel("美国科罗拉多州丹佛"))
            assertEquals("Henan", localizedPlaceLabel("Henan"))
            Locale.setDefault(Locale.SIMPLIFIED_CHINESE)
            assertEquals("河南省", localizedPlaceLabel("河南省"))
        } finally {
            Locale.setDefault(before)
        }
    }

    @Test
    fun postmarkTiltIsStableAndBounded() {
        assertEquals(postmarkTilt(42), postmarkTilt(42))
        for (id in 1..200) {
            val tilt = postmarkTilt(id)
            assertTrue(tilt in -6f..6f)
        }
    }
}
