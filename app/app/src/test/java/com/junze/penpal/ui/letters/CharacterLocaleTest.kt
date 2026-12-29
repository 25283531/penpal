package com.junze.penpal.ui.letters

import com.junze.penpal.data.api.CharacterDto
import java.util.Locale
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Test

/** English UI must show English profile fields (dual-field DTO). */
class CharacterLocaleTest {

    private val original: Locale = Locale.getDefault()

    @After
    fun restore() {
        Locale.setDefault(original)
    }

    private fun character() = CharacterDto(
        id = "US02",
        name = "Test",
        occupation = "退休消防员／木工",
        occupationEn = "Retired firefighter / woodworker",
        city = "美国科罗拉多州丹佛",
        cityEn = "Denver, Colorado, USA",
        personality = "沉稳",
        personalityEn = "Steady",
        hobbies = listOf("徒步"),
        hobbiesEn = listOf("Hiking"),
        topics = listOf("家人"),
        topicsEn = listOf("Family")
    )

    @Test
    fun englishUiPicksEnglishFields() {
        Locale.setDefault(Locale.ENGLISH)
        val c = character()
        assertEquals("Retired firefighter / woodworker", c.displayOccupation)
        assertEquals("Denver, Colorado, USA", c.displayCity)
        assertEquals("Steady", c.displayPersonality)
        assertEquals(listOf("Hiking"), c.displayHobbies)
        assertEquals(listOf("Family"), c.displayTopics)
        assertEquals(", ", listSeparator())
    }

    @Test
    fun chineseUiPicksChineseFields() {
        Locale.setDefault(Locale.CHINESE)
        val c = character()
        assertEquals("退休消防员／木工", c.displayOccupation)
        assertEquals("美国科罗拉多州丹佛", c.displayCity)
        assertEquals(listOf("徒步"), c.displayHobbies)
        assertEquals("、", listSeparator())
    }

    @Test
    fun missingEnglishFallsBackToPrimary() {
        Locale.setDefault(Locale.ENGLISH)
        val c = CharacterDto(id = "X01", name = "Test", occupation = "教师")
        assertEquals("教师", c.displayOccupation)
    }
}
