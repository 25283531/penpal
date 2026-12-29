package com.junze.penpal.ui.theme

import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Shapes
import androidx.compose.material3.Typography
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp

/**
 * Editorial / letter-paper design language.
 *
 * Warm-white paper ground, ink text, and a single cinnabar (postmark
 * red) accent used sparingly — for the AI postmark label, the selected
 * tab, primary actions and small rules. Serif type carries headlines
 * and letter bodies; sans stays for UI metadata (dates, counts,
 * buttons) so the two voices read like print vs. handwriting margins.
 * Corners are nearly square, like cut paper / an envelope, and spacing
 * is generous ([PenpalSpacing]) rather than dense.
 */

// ---- Paper & ink (light) ----
val PaperBg = Color(0xFFFAF6EC)          // warm-white letter paper
val PaperSurface = Color(0xFFFFFDF7)     // a fresh sheet on the desk
val PaperCard = Color(0xFFF5EFE0)        // slightly aged card / envelope
val Ink = Color(0xFF2B2620)              // body ink
val InkMuted = Color(0xFF7A6F5F)         // pencil-grey metadata
val Cinnabar = Color(0xFFB23A2A)         // 朱砂 / postmark red accent
val CinnabarSoft = Color(0xFFF3DED4)     // pale seal-wax wash
val RuleLine = Color(0xFFE0D3B8)         // ruled-line / hairline border
val FadedIndigo = Color(0xFF4A5A6A)      // secondary: faded fountain-pen blue
val SuccessGreen = Color(0xFF5A7A4A)

// ---- Slowfriend P0 tokens (envelope / stamp / postmark) ----
// Direction is told by ink colour: the sending postmark is cinnabar,
// the receiving postmark is postmark indigo. Ari keeps its blue-grey
// so the explicitly-AI confidant never reads as a human sender.
val PostmarkCinnabar = Cinnabar
val PostmarkIndigo = Color(0xFF3E5A78)
val AriBlueGrey = Color(0xFF607D9B)
val WaxSeal = Color(0xFF9E2F22)
val PhotoPaperWhite = Color(0xFFFFFEFA)

/** Low-saturation stamp ground per character country code. These are
 * invented colour blocks only — never a real stamp design, postal
 * logo or denomination. Unknown codes fall back to aged paper. */
fun stampColorForCountry(code: String): Color = when (code.uppercase()) {
    "US" -> Color(0xFF4A5A7A)
    "UK" -> Color(0xFFA34A3E)
    "CA" -> Color(0xFFB05244)
    "AU" -> Color(0xFFB07F3C)
    "SG" -> Color(0xFFA83E36)
    "TW" -> Color(0xFF4E7A5A)
    "HK" -> Color(0xFF557A5E)
    "AI" -> AriBlueGrey
    else -> PaperCard
}

/** Handwritten placeholder voice for envelope addressee, salutation
 * and signature until per-character fonts land (P1). Body text stays
 * in [LetterBodyStyle] for readability. */
val HandwrittenStyle = TextStyle(
    fontFamily = FontFamily.Cursive,
    fontWeight = FontWeight.Medium,
    fontSize = 22.sp,
    lineHeight = 28.sp
)

val SignatureStyle = TextStyle(
    fontFamily = FontFamily.Cursive,
    fontWeight = FontWeight.Medium,
    fontSize = 20.sp,
    lineHeight = 26.sp
)

private val LightColors = lightColorScheme(
    primary = Cinnabar,
    onPrimary = Color(0xFFFFF8F0),
    primaryContainer = CinnabarSoft,
    onPrimaryContainer = Color(0xFF6E2115),
    secondary = FadedIndigo,
    onSecondary = Color(0xFFFFF8F0),
    secondaryContainer = Color(0xFFE4E7E4),
    onSecondaryContainer = Color(0xFF2E3B47),
    tertiary = InkMuted,
    onTertiary = Color(0xFFFFF8F0),
    background = PaperBg,
    onBackground = Ink,
    surface = PaperSurface,
    onSurface = Ink,
    surfaceVariant = PaperCard,
    onSurfaceVariant = InkMuted,
    outline = RuleLine,
    outlineVariant = RuleLine,
    error = Color(0xFF9E2B1E),
    onError = Color(0xFFFFF8F0)
)

// Dark mode is the same desk at night: deep ink-brown paper, warm
// off-white ink, cinnabar lifted so the postmark still reads.
private val DarkColors = darkColorScheme(
    primary = Color(0xFFE08A76),
    onPrimary = Color(0xFF3A140C),
    primaryContainer = Color(0xFF5C2A1E),
    onPrimaryContainer = Color(0xFFF3DED4),
    secondary = Color(0xFFA9BCCB),
    onSecondary = Color(0xFF1E2A35),
    secondaryContainer = Color(0xFF33424F),
    onSecondaryContainer = Color(0xFFE4E7E4),
    tertiary = Color(0xFFC9BBA3),
    onTertiary = Color(0xFF33291B),
    background = Color(0xFF1E1B16),
    onBackground = Color(0xFFF0E7D5),
    surface = Color(0xFF29241D),
    onSurface = Color(0xFFF0E7D5),
    surfaceVariant = Color(0xFF332C22),
    onSurfaceVariant = Color(0xFFC9BBA3),
    outline = Color(0xFF55483A),
    outlineVariant = Color(0xFF55483A),
    error = Color(0xFFFFB4A3),
    onError = Color(0xFF3A140C)
)

/** Generous, print-like spacing tokens shared by every screen. */
object PenpalSpacing {
    /** Horizontal page margin. */
    val page = 24.dp

    /** Gap between major sections. */
    val section = 28.dp

    /** Padding inside a paper card / envelope. */
    val card = 20.dp

    /** Gap between list items. */
    val item = 16.dp

    /** Tight gap inside a block (title -> body). */
    val tight = 8.dp
}

/**
 * Letter body: serif, left-aligned, natural leading, no first-line
 * indent (the indent made short English lines look centred like a
 * title — user screenshot 2026-12-29). Paragraph spacing comes from
 * blank lines / spacers, not indentation. Used for the read-letter
 * page (per paragraph) and the write-letter editor, so writing and
 * reading share one sheet of paper.
 */
val LetterBodyStyle = TextStyle(
    fontFamily = FontFamily.Serif,
    fontWeight = FontWeight.Normal,
    fontSize = 16.sp,
    lineHeight = 26.sp,
    letterSpacing = 0.2.sp,
    textAlign = TextAlign.Start
)

private val AppTypography = Typography(
    displaySmall = TextStyle(
        fontFamily = FontFamily.Serif,
        fontWeight = FontWeight.SemiBold,
        fontSize = 28.sp,
        lineHeight = 36.sp
    ),
    headlineMedium = TextStyle(
        fontFamily = FontFamily.Serif,
        fontWeight = FontWeight.SemiBold,
        fontSize = 23.sp,
        lineHeight = 32.sp
    ),
    headlineSmall = TextStyle(
        fontFamily = FontFamily.Serif,
        fontWeight = FontWeight.SemiBold,
        fontSize = 20.sp,
        lineHeight = 28.sp
    ),
    titleLarge = TextStyle(
        fontFamily = FontFamily.Serif,
        fontWeight = FontWeight.SemiBold,
        fontSize = 19.sp,
        lineHeight = 26.sp
    ),
    titleMedium = TextStyle(
        fontFamily = FontFamily.Serif,
        fontWeight = FontWeight.SemiBold,
        fontSize = 16.sp,
        lineHeight = 23.sp
    ),
    titleSmall = TextStyle(
        fontFamily = FontFamily.Serif,
        fontWeight = FontWeight.Medium,
        fontSize = 14.sp,
        lineHeight = 20.sp
    ),
    // bodyLarge is the letter voice (serif); bodyMedium/Small stay sans
    // for metadata so dates and counts never compete with the letter.
    bodyLarge = TextStyle(
        fontFamily = FontFamily.Serif,
        fontWeight = FontWeight.Normal,
        fontSize = 15.sp,
        lineHeight = 26.sp,
        letterSpacing = 0.3.sp
    ),
    bodyMedium = TextStyle(
        fontFamily = FontFamily.Default,
        fontWeight = FontWeight.Normal,
        fontSize = 13.sp,
        lineHeight = 20.sp
    ),
    bodySmall = TextStyle(
        fontFamily = FontFamily.Default,
        fontWeight = FontWeight.Normal,
        fontSize = 12.sp,
        lineHeight = 18.sp
    ),
    labelLarge = TextStyle(
        fontFamily = FontFamily.Default,
        fontWeight = FontWeight.Medium,
        fontSize = 13.sp,
        lineHeight = 18.sp,
        letterSpacing = 0.6.sp
    ),
    labelMedium = TextStyle(
        fontFamily = FontFamily.Default,
        fontWeight = FontWeight.Medium,
        fontSize = 12.sp,
        lineHeight = 16.sp,
        letterSpacing = 0.8.sp
    ),
    labelSmall = TextStyle(
        fontFamily = FontFamily.Default,
        fontWeight = FontWeight.Medium,
        fontSize = 11.sp,
        lineHeight = 15.sp,
        letterSpacing = 1.sp
    )
)

// Cut-paper corners: barely rounded, never bubbly.
private val PaperShapes = Shapes(
    extraSmall = RoundedCornerShape(2.dp),
    small = RoundedCornerShape(3.dp),
    medium = RoundedCornerShape(4.dp),
    large = RoundedCornerShape(6.dp),
    extraLarge = RoundedCornerShape(8.dp)
)

@Composable
fun PenpalTheme(content: @Composable () -> Unit) {
    val colors = if (isSystemInDarkTheme()) DarkColors else LightColors
    MaterialTheme(
        colorScheme = colors,
        typography = AppTypography,
        shapes = PaperShapes,
        content = content
    )
}
