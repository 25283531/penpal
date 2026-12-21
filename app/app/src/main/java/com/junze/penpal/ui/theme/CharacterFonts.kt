package com.junze.penpal.ui.theme

import androidx.compose.runtime.Composable
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.Font
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.sp
import com.junze.penpal.R

/**
 * Slowfriend P1 per-character fonts (§7 of the redesign plan).
 *
 * The character's own hand appears ONLY where a real letter carries
 * handwriting: the salutation, the signature and the envelope
 * addressee (plus the motto on the detail page). Letter bodies stay
 * in the unified readable serif ([LetterBodyStyle]) for everyone —
 * a full handwriting body is a readability red line.
 *
 * Five English groups + Ari's typewriter voice, mapped by character
 * id below. Chinese handwriting uses one subsetted face (Ma Shan
 * Zheng, ~1,300 common characters + every character in the cast's
 * names/mottos/cities); glyphs it lacks — notably the traditional
 * 陳 / 偉 in TW/HK names — fall back to the system font for those
 * characters only, per the plan's traditional-Chinese fallback
 * strategy (no suitable open traditional handwriting face found).
 * English faces are subsetted to Latin + punctuation.
 *
 * Licences (verified 2026-12-21 against google/fonts, full texts in
 * assets/licenses/): Caveat, Patrick Hand, EB Garamond, Kalam and
 * Ma Shan Zheng are SIL OFL 1.1; Special Elite is Apache 2.0.
 *
 * The user can switch character fonts off in Me → entries; then
 * every voice falls back to the unified serif/cursive defaults.
 */
val LocalCharacterFontsEnabled = staticCompositionLocalOf { true }

private val CaveatFamily = FontFamily(
    Font(R.font.caveat_medium, FontWeight.Medium),
    Font(R.font.caveat_bold, FontWeight.Bold)
)
private val PatrickHandFamily = FontFamily(
    Font(R.font.patrick_hand, FontWeight.Normal),
    Font(R.font.patrick_hand, FontWeight.Medium),
    Font(R.font.patrick_hand, FontWeight.Bold)
)
private val EbGaramondItalicFamily = FontFamily(
    Font(R.font.eb_garamond_italic_medium, FontWeight.Medium, FontStyle.Italic),
    Font(R.font.eb_garamond_italic_semibold, FontWeight.SemiBold, FontStyle.Italic),
    Font(R.font.eb_garamond_italic_semibold, FontWeight.Bold, FontStyle.Italic)
)
private val KalamFamily = FontFamily(
    Font(R.font.kalam_regular, FontWeight.Normal),
    Font(R.font.kalam_regular, FontWeight.Medium),
    Font(R.font.kalam_bold, FontWeight.Bold)
)
private val SpecialEliteFamily = FontFamily(
    Font(R.font.special_elite, FontWeight.Normal),
    Font(R.font.special_elite, FontWeight.Medium),
    Font(R.font.special_elite, FontWeight.Bold)
)
val MaShanZhengFamily = FontFamily(
    Font(R.font.ma_shan_zheng, FontWeight.Normal),
    Font(R.font.ma_shan_zheng, FontWeight.Medium),
    Font(R.font.ma_shan_zheng, FontWeight.Bold)
)

/** The five English voices + Ari, per plan §7.2. */
enum class CharacterFontGroup { WARM, NEAT, CLASSIC, CASUAL, TYPEWRITER }

/**
 * Character id -> font group (plan §7.2 mapping, by temperament /
 * occupation). Unknown ids get the warm hand. Chinese-script
 * characters (SG01/TW01/TW02/HK01) keep their English group for
 * Latin text; their Chinese glyphs come from [MaShanZhengFamily]
 * via [characterHandStyle]'s script check.
 */
fun characterFontGroup(characterId: String): CharacterFontGroup = when (characterId) {
    // A 温润手写 Caveat: Sofia, Priya, Claire, Nur Aisyah, Sarah
    "US03", "UK03", "CA01", "SG02", "AU01" -> CharacterFontGroup.WARM
    // B 工整印刷手写 Patrick Hand: James, David, Thomas, Liam, 林志豪, 陳志偉
    "US02", "US04", "UK02", "AU02", "TW02", "HK01" -> CharacterFontGroup.NEAT
    // C 古典衬线斜体 EB Garamond Italic: Maggie, Walter, Josephine, Clara
    "US01", "US05", "CA03", "UK01" -> CharacterFontGroup.CLASSIC
    // D 随性涂鸦 Kalam: Earl, Noah, Helen, Mei-Lin (plan: D, B if too loose)
    "US06", "CA02", "AU03", "SG01" -> CharacterFontGroup.CASUAL
    // E 中文人物组: 陳怡君 — Chinese face leads, Latin in Caveat
    "TW01" -> CharacterFontGroup.WARM
    // Ari: typewriter — the font itself is the AI-identity signal
    "AI01" -> CharacterFontGroup.TYPEWRITER
    else -> CharacterFontGroup.WARM
}

fun characterFontFamily(characterId: String): FontFamily =
    when (characterFontGroup(characterId)) {
        CharacterFontGroup.WARM -> CaveatFamily
        CharacterFontGroup.NEAT -> PatrickHandFamily
        CharacterFontGroup.CLASSIC -> EbGaramondItalicFamily
        CharacterFontGroup.CASUAL -> KalamFamily
        CharacterFontGroup.TYPEWRITER -> SpecialEliteFamily
    }

/** True when [text] contains CJK characters (Chinese handwriting face). */
fun containsCjk(text: String): Boolean =
    text.any { it in '\u3400'..'\u9FFF' || it in '\uF900'..'\uFAFF' }

/**
 * Handwriting style for [characterId] writing [text]: the character's
 * English group for Latin text, Ma Shan Zheng when the text itself is
 * Chinese (a Chinese salutation in Caveat would fall back to system
 * sans and lose the hand entirely). [sizeSp] defaults to the 22sp
 * envelope/salutation size (handwriting faces read small, plan §7.1
 * floor is 19sp). When the user turned character fonts off, this is
 * the old unified cursive placeholder.
 */
@Composable
fun characterHandStyle(
    characterId: String,
    text: String,
    sizeSp: Int = 22,
    bold: Boolean = false
): TextStyle {
    if (!LocalCharacterFontsEnabled.current) {
        return HandwrittenStyle.copy(
            fontSize = sizeSp.sp,
            lineHeight = (sizeSp + 6).sp,
            fontWeight = if (bold) FontWeight.Bold else FontWeight.Medium
        )
    }
    val family = if (containsCjk(text) && characterId != "AI01") {
        MaShanZhengFamily
    } else {
        characterFontFamily(characterId)
    }
    // EB Garamond italic and Special Elite read at true size; the
    // handwriting faces need the bump already in sizeSp.
    val size = when (characterFontGroup(characterId)) {
        CharacterFontGroup.CLASSIC, CharacterFontGroup.TYPEWRITER ->
            (sizeSp - 3).coerceAtLeast(16)
        else -> sizeSp
    }
    return TextStyle(
        fontFamily = family,
        fontWeight = if (bold) FontWeight.Bold else FontWeight.Medium,
        fontStyle = if (characterFontGroup(characterId) == CharacterFontGroup.CLASSIC) {
            FontStyle.Italic
        } else {
            FontStyle.Normal
        },
        fontSize = size.sp,
        lineHeight = (size + 7).sp
    )
}

/** The user's own hand (envelope addressee on sent letters, draft
 * signature): Ma Shan Zheng for Chinese, Caveat for Latin. */
@Composable
fun userHandStyle(text: String, sizeSp: Int = 22): TextStyle {
    if (!LocalCharacterFontsEnabled.current) {
        return HandwrittenStyle.copy(fontSize = sizeSp.sp, lineHeight = (sizeSp + 6).sp)
    }
    return TextStyle(
        fontFamily = if (containsCjk(text)) MaShanZhengFamily else CaveatFamily,
        fontWeight = FontWeight.Medium,
        fontSize = sizeSp.sp,
        lineHeight = (sizeSp + 7).sp
    )
}
