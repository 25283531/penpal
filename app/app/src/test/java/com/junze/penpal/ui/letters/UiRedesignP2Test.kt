package com.junze.penpal.ui.letters

import com.junze.penpal.data.api.CharacterDto
import com.junze.penpal.data.api.CharacterPhotoDto
import com.junze.penpal.data.api.LetterDto
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Slowfriend UI P2 pure logic: backend photo-layer visibility,
 * enclosed-photo album gathering, Ari's abstract layers.
 */
class UiRedesignP2Test {

    private fun layer(
        id: String, layer: String, required: Int, opened: Boolean?
    ) = CharacterPhotoDto(
        photoId = id, layer = layer, requiredReplies = required,
        opened = opened,
        photoUrl = if (opened == true) "/static/photos/x/$layer.jpg?exp=1&sig=s" else null
    )

    @Test
    fun photoSlots_backendLayersWin_ariHasTwoAbstract() {
        val ari = CharacterDto(
            id = "AI01", name = "Ari", isAiPersona = true,
            photoLayers = listOf(
                layer("AI01:life1", "life1", 2, false),
                layer("AI01:life2", "life2", 5, false)
            )
        )
        // Nothing received yet: no slots, no placeholders.
        assertEquals(0, ari.photoSlots().size)
        val human = CharacterDto(
            id = "US01", name = "Maggie",
            photoLayers = listOf(
                layer("US01:life1", "life1", 2, true),
                layer("US01:life2", "life2", 5, false),
                layer("US01:life3", "life3", 9, false)
            )
        )
        // Only the received layer shows.
        assertEquals(1, human.photoSlots().size)
        assertEquals("US01:life1", human.photoSlots()[0].photoId)
    }

    @Test
    fun photoLayerOpened_backendFieldWinsOverLocalCount() {
        // Backend says unopened (e.g. crisis replies counted locally):
        // stay closed even though the local count reached 9.
        val closed = layer("US01:life3", "life3", 9, opened = false)
        assertFalse(photoLayerOpened(closed, replyCount = 9, slotIndex = 2, isAiPersona = false))
        // Backend says opened (enclosed): face-up regardless of count.
        val open = layer("US01:life1", "life1", 2, opened = true)
        assertTrue(photoLayerOpened(open, replyCount = 0, slotIndex = 0, isAiPersona = false))
        // No backend field / not received: closed at any count —
        // timing is judged server-side, never counted client-side.
        val legacy = layer("US01:life2", "life2", 5, opened = null)
        assertFalse(photoLayerOpened(legacy, replyCount = 99, slotIndex = 1, isAiPersona = false))
    }

    @Test
    fun enclosedPhotosInThread_gathersAndDedupes() {
        fun reply(id: Int, photo: CharacterPhotoDto?) = LetterDto(
            id = id, characterId = "US01", direction = "ai",
            text = "x", enclosedPhoto = photo
        )
        val life1 = layer("US01:life1", "life1", 2, opened = true)
        val life2 = layer("US01:life2", "life2", 5, opened = true)
        val thread = listOf(
            reply(1, null), reply(2, life1), reply(3, null),
            reply(4, life1), reply(5, life2)
        )
        assertEquals(
            listOf("US01:life1", "US01:life2"),
            enclosedPhotosInThread(thread).map { it.photoId }
        )
        assertTrue(enclosedPhotosInThread(emptyList()).isEmpty())
    }

    @Test
    fun resolvePhotoUrl_signedRelativePathResolves() {
        val url = resolvePhotoUrl("/static/photos/US01/life1.jpg?exp=9&sig=abc")
        assertTrue(url!!.startsWith("https://"))
        assertTrue(url.endsWith("/static/photos/US01/life1.jpg?exp=9&sig=abc"))
        assertEquals(null, resolvePhotoUrl(null))
        assertEquals(null, resolvePhotoUrl("http://example.com/x.jpg"))
    }
}
