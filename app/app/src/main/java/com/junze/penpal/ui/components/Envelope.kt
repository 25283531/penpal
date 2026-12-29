package com.junze.penpal.ui.components

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.rotate
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.PathEffect
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.junze.penpal.R
import com.junze.penpal.data.api.LetterDto
import com.junze.penpal.ui.theme.characterHandStyle
import com.junze.penpal.ui.theme.userHandStyle
import com.junze.penpal.ui.theme.PostmarkIndigo
import com.junze.penpal.ui.theme.WaxSeal
import com.junze.penpal.ui.theme.stampColorForCountry
import java.time.LocalDate
import java.time.format.DateTimeFormatter
import java.util.Locale
import kotlin.math.abs

/**
 * Slowfriend P0 envelope language: stamp with perforated edge, twin
 * postmarks (sending in cinnabar, receiving in indigo), wax seal for
 * an unopened reply, and a dashed route for a letter still on its
 * way. Everything is drawn in Compose — no image assets, no real
 * stamp artwork, no postal logos or denominations.
 *
 * Honesty rules baked in here:
 * - The character's place comes from the backend `city` field as-is.
 * - The user's place is country + province/state from the backend
 *   postmark snapshot on the letter (P2), falling back to the system
 *   region country for older letters. A precise city is never
 *   invented: no region -> blank postmark arc.
 * - In-transit progress is the backend delivery stage, mapped to a
 *   fixed dot position; the client invents no finer progress.
 * - Expected arrival shows a DATE only, never a countdown.
 */

/** Country code from a character id prefix ("US01" -> "US", "AI01" -> "AI"). */
fun countryCodeForCharacterId(characterId: String): String =
    characterId.takeWhile { it.isLetter() }.uppercase().ifBlank { "AI" }

/** Stamp corner label: country code, never a real denomination. */
fun stampCountryLabel(characterId: String): String =
    when (val code = countryCodeForCharacterId(characterId)) {
        "UK" -> "UK"
        else -> code
    }

/**
 * User region for postmarks: display country of [countryCode] in
 * [locale], or "" when unknown. Province/state would join here once
 * the backend carries it; city is never fabricated.
 */
fun userRegionLabel(countryCode: String?, locale: Locale = Locale.getDefault()): String {
    val code = countryCode?.trim()?.uppercase().orEmpty()
    if (code.isBlank()) return ""
    val name = Locale.Builder().setRegion(code).build().getDisplayCountry(locale)
    // getDisplayCountry echoes the code back for unknown regions.
    return if (name.equals(code, ignoreCase = true)) "" else name
}

/** Current system-region country label ("" when the device has none). */
fun currentUserRegionLabel(): String = userRegionLabel(Locale.getDefault().country)

/** "21 DEC 2026" postmark date, or "" when unparseable. */
fun postmarkDate(raw: String?): String {
    val parsed = parseShanghaiDateTime(raw) ?: return ""
    return parsed.format(DateTimeFormatter.ofPattern("d MMM yyyy", Locale.ENGLISH)).uppercase()
}

/** A user letter whose reply has not arrived yet. */
fun isInTransit(letter: LetterDto): Boolean =
    letter.direction == "user" && letter.status == "in_transit"

/** Fixed route-dot position per backend delivery stage (P0 §3.2). */
fun deliveryStageFraction(stage: String?): Float = when (stage) {
    "posted" -> 0.10f
    "collected" -> 0.30f
    "in_transit" -> 0.55f
    "out_for_delivery" -> 0.80f
    "replying" -> 0.95f
    "delivered" -> 1.0f
    else -> 0.10f
}

private fun uiIsEnglish(): Boolean =
    Locale.getDefault().language == Locale.ENGLISH.language

private fun String.containsCjk(): Boolean =
    any { it in '一'..'鿿' }

/** Chinese province/state names as stored in region snapshots ->
 * English, for the English UI. Exact names only; nothing invented. */
private val CN_REGION_EN = mapOf(
    "北京" to "Beijing", "天津" to "Tianjin", "上海" to "Shanghai",
    "重庆" to "Chongqing", "河北" to "Hebei", "山西" to "Shanxi",
    "辽宁" to "Liaoning", "吉林" to "Jilin", "黑龙江" to "Heilongjiang",
    "江苏" to "Jiangsu", "浙江" to "Zhejiang", "安徽" to "Anhui",
    "福建" to "Fujian", "江西" to "Jiangxi", "山东" to "Shandong",
    "河南" to "Henan", "湖北" to "Hubei", "湖南" to "Hunan",
    "广东" to "Guangdong", "海南" to "Hainan", "四川" to "Sichuan",
    "贵州" to "Guizhou", "云南" to "Yunnan", "陕西" to "Shaanxi",
    "甘肃" to "Gansu", "青海" to "Qinghai", "台湾" to "Taiwan",
    "内蒙古" to "Inner Mongolia", "广西" to "Guangxi",
    "西藏" to "Tibet", "宁夏" to "Ningxia", "新疆" to "Xinjiang",
    "香港" to "Hong Kong", "澳门" to "Macau"
)

/**
 * Place snapshot label in the UI language. Snapshots were stamped
 * in Chinese (user province, character city as seeded); in the
 * English UI the character side uses its localized city and the
 * user side maps the province name. An unmappable Chinese place
 * renders blank rather than leaking Chinese or inventing a place.
 */
fun localizedPlaceLabel(place: String?, characterCity: String? = null): String {
    val raw = place?.trim().orEmpty()
    if (!uiIsEnglish()) return raw
    val city = characterCity?.trim().orEmpty()
    if (city.isNotBlank() && !city.containsCjk() &&
        (raw.isBlank() || raw.containsCjk())
    ) {
        return city
    }
    if (!raw.containsCjk()) return raw
    val bare = raw.removeSuffix("省").removeSuffix("市")
        .removeSuffix("自治区").removeSuffix("特别行政区")
    return CN_REGION_EN[raw] ?: CN_REGION_EN[bare] ?: ""
}

/**
 * Delivery stage line in the UI language, built from the backend
 * stage code. The backend `delivery_stage_text` is Chinese-only,
 * so it is only a fallback for unknown stages in the Chinese UI.
 */
@Composable
fun deliveryStageText(
    letter: LetterDto,
    characterName: String? = null,
    characterCity: String? = null
): String {
    val name = characterName?.takeIf { it.isNotBlank() }
    val city = characterCity?.takeIf { it.isNotBlank() }
    return when (letter.deliveryStage) {
        "posted" -> stringResource(R.string.delivery_posted)
        "collected" -> stringResource(R.string.delivery_collected)
        "in_transit" -> if (city != null && name != null) {
            stringResource(R.string.delivery_in_transit, city, name)
        } else {
            stringResource(R.string.delivery_in_transit_generic)
        }
        "out_for_delivery" -> if (name != null) {
            stringResource(R.string.delivery_out_for_delivery, name)
        } else {
            stringResource(R.string.delivery_out_for_delivery_generic)
        }
        "replying" -> if (name != null) {
            stringResource(R.string.delivery_replying, name)
        } else {
            stringResource(R.string.delivery_replying_generic)
        }
        "delivered" -> stringResource(R.string.delivery_delivered)
        else -> letter.deliveryStageText
            ?.takeIf { it.isNotBlank() && !(uiIsEnglish() && it.containsCjk()) }
            .orEmpty()
    }
}

/** Stable per-letter postmark tilt (-6..6 degrees, same every open). */
fun postmarkTilt(letterId: Int, salt: Int = 0): Float =
    ((abs(letterId * 31 + salt * 17) % 13) - 6).toFloat()

/**
 * Expected-arrival line: date only ("预计 12月24日 到达"), "预计今天到达"
 * when due today or overdue, "" when the backend gave no date.
 */
@Composable
fun expectedArrivalText(expectedReplyAt: String?, replyDueAt: String?): String {
    val raw = expectedReplyAt?.takeIf { it.isNotBlank() }
        ?: replyDueAt?.takeIf { it.isNotBlank() } ?: return ""
    val parsed = parseShanghaiDateTime(raw) ?: return ""
    return if (parsed.toLocalDate() <= LocalDate.now(SHANGHAI_ZONE)) {
        stringResource(R.string.envelope_expected_today)
    } else {
        stringResource(R.string.envelope_expected_arrival, formatDateShanghai(raw))
    }
}

/** Perforated stamp: colour ground, country code, SLOW in the
 * denomination corner, scalloped edge punched in paper colour. */
@Composable
fun Stamp(
    characterId: String,
    modifier: Modifier = Modifier,
    width: Dp = 46.dp,
    height: Dp = 56.dp
) {
    val ground = stampColorForCountry(countryCodeForCharacterId(characterId))
    val paper = MaterialTheme.colorScheme.surface
    Box(
        modifier = modifier
            .size(width, height)
            .background(ground),
        contentAlignment = Alignment.Center
    ) {
        Box(
            modifier = Modifier
                .matchParentSize()
                .padding(5.dp)
                .border(1.dp, paper.copy(alpha = 0.75f))
        )
        Column(horizontalAlignment = Alignment.CenterHorizontally) {
            Text(
                text = if (countryCodeForCharacterId(characterId) == "AI") "✦" else "❀",
                color = paper,
                fontSize = 15.sp
            )
            Text(
                text = stampCountryLabel(characterId),
                color = paper,
                style = MaterialTheme.typography.labelSmall,
                fontWeight = FontWeight.Bold
            )
            Text(
                text = stringResource(R.string.stamp_slow),
                color = paper.copy(alpha = 0.85f),
                fontSize = 7.sp,
                letterSpacing = 1.sp
            )
        }
        // Perforation: paper-coloured semicircles along every edge.
        Canvas(modifier = Modifier.matchParentSize()) {
            val step = 7.dp.toPx()
            val r = 2.4.dp.toPx()
            var x = step / 2
            while (x < size.width) {
                drawCircle(paper, r, Offset(x, 0f))
                drawCircle(paper, r, Offset(x, size.height))
                x += step
            }
            var y = step / 2
            while (y < size.height) {
                drawCircle(paper, r, Offset(0f, y))
                drawCircle(paper, r, Offset(size.width, y))
                y += step
            }
        }
    }
}

/**
 * Round double-ring postmark. [place] is the top arc (city for a
 * character, country-only for the user, "" leaves the arc blank),
 * [dateRaw] the middle line, [bottom] the lower arc (country code).
 */
@Composable
fun Postmark(
    place: String,
    dateRaw: String?,
    bottom: String,
    color: Color,
    tilt: Float,
    modifier: Modifier = Modifier,
    diameter: Dp = 66.dp
) {
    val ink = color.copy(alpha = 0.88f)
    Box(
        modifier = modifier
            .size(diameter)
            .rotate(tilt),
        contentAlignment = Alignment.Center
    ) {
        Canvas(modifier = Modifier.matchParentSize()) {
            val stroke = 1.4.dp.toPx()
            drawCircle(ink, size.width / 2 - stroke, center, style = Stroke(stroke))
            drawCircle(ink, size.width / 2 - 5.dp.toPx(), center, style = Stroke(stroke * 0.7f))
        }
        Column(
            horizontalAlignment = Alignment.CenterHorizontally,
            modifier = Modifier.padding(horizontal = 7.dp)
        ) {
            if (place.isNotBlank()) {
                Text(
                    text = place,
                    color = ink,
                    fontSize = 8.sp,
                    lineHeight = 9.sp,
                    fontWeight = FontWeight.Bold,
                    textAlign = TextAlign.Center,
                    maxLines = 2,
                    overflow = TextOverflow.Ellipsis
                )
            }
            val date = postmarkDate(dateRaw)
            if (date.isNotBlank()) {
                Text(
                    text = date,
                    color = ink,
                    fontSize = 8.sp,
                    lineHeight = 9.sp,
                    fontWeight = FontWeight.Bold,
                    textAlign = TextAlign.Center,
                    maxLines = 1
                )
            }
            if (bottom.isNotBlank()) {
                Text(
                    text = bottom,
                    color = ink,
                    fontSize = 7.sp,
                    lineHeight = 8.sp,
                    letterSpacing = 1.sp,
                    textAlign = TextAlign.Center,
                    maxLines = 1
                )
            }
        }
    }
}

/** Dashed in-transit route: origin dot, stage dot, destination dot. */
@Composable
fun InTransitRoute(
    fromLabel: String,
    toLabel: String,
    stage: String?,
    modifier: Modifier = Modifier
) {
    val lineColor = MaterialTheme.colorScheme.primary
    val muted = MaterialTheme.colorScheme.onSurfaceVariant
    Column(modifier = modifier.fillMaxWidth()) {
        Canvas(
            modifier = Modifier
                .fillMaxWidth()
                .height(18.dp)
        ) {
            val y = size.height / 2
            val startX = 6.dp.toPx()
            val endX = size.width - 6.dp.toPx()
            drawLine(
                color = lineColor.copy(alpha = 0.65f),
                start = Offset(startX, y),
                end = Offset(endX, y),
                strokeWidth = 1.6.dp.toPx(),
                pathEffect = PathEffect.dashPathEffect(floatArrayOf(7f, 6f))
            )
            drawCircle(muted, 3.5.dp.toPx(), Offset(startX, y))
            drawCircle(
                lineColor, 3.5.dp.toPx(), Offset(endX, y),
                style = Stroke(1.6.dp.toPx())
            )
            val dotX = startX + (endX - startX) * deliveryStageFraction(stage)
            drawCircle(lineColor, 5.dp.toPx(), Offset(dotX, y))
            drawCircle(Color.White, 2.dp.toPx(), Offset(dotX, y))
        }
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween
        ) {
            Text(
                text = fromLabel,
                style = MaterialTheme.typography.bodySmall,
                color = muted,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
                modifier = Modifier.weight(1f)
            )
            Text(
                text = toLabel,
                style = MaterialTheme.typography.bodySmall,
                color = muted,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
                textAlign = TextAlign.End,
                modifier = Modifier.weight(1f)
            )
        }
    }
}

/** Blank envelope line drawing for the empty mailbox. */
@Composable
fun EmptyEnvelopeArt(modifier: Modifier = Modifier) {
    val line = MaterialTheme.colorScheme.onSurfaceVariant.copy(alpha = 0.7f)
    val accent = MaterialTheme.colorScheme.primary.copy(alpha = 0.8f)
    Canvas(
        modifier = modifier.size(width = 190.dp, height = 118.dp)
    ) {
        val stroke = 1.6.dp.toPx()
        drawRect(line, style = Stroke(stroke))
        // Flap diagonals meeting at centre.
        drawLine(line, Offset(0f, 0f), Offset(size.width / 2, size.height * 0.55f), stroke)
        drawLine(line, Offset(size.width, 0f), Offset(size.width / 2, size.height * 0.55f), stroke)
        drawLine(
            line.copy(alpha = 0.5f),
            Offset(0f, size.height), Offset(size.width * 0.38f, size.height * 0.52f), stroke
        )
        drawLine(
            line.copy(alpha = 0.5f),
            Offset(size.width, size.height), Offset(size.width * 0.62f, size.height * 0.52f), stroke
        )
        // Stamp outline, top right.
        val sw = 30.dp.toPx()
        val sh = 38.dp.toPx()
        drawRect(
            accent,
            topLeft = Offset(size.width - sw - 10.dp.toPx(), 10.dp.toPx()),
            size = androidx.compose.ui.geometry.Size(sw, sh),
            style = Stroke(stroke, pathEffect = PathEffect.dashPathEffect(floatArrayOf(5f, 4f)))
        )
        // Postmark circle overlapping the stamp.
        drawCircle(
            accent, 17.dp.toPx(),
            Offset(size.width - sw - 14.dp.toPx(), 30.dp.toPx()),
            style = Stroke(stroke)
        )
        // Address lines.
        val addrY = size.height * 0.68f
        drawLine(line, Offset(22.dp.toPx(), addrY), Offset(size.width * 0.55f, addrY), stroke)
        drawLine(
            line.copy(alpha = 0.6f),
            Offset(22.dp.toPx(), addrY + 14.dp.toPx()),
            Offset(size.width * 0.42f, addrY + 14.dp.toPx()), stroke
        )
    }
}

/**
 * One letter as an envelope. Received: character stamp + sending
 * postmark (their city) + receiving postmark (user country, arrival
 * date), wax seal while unread, fold line once opened. Sent: user
 * sending postmark (country only) + stamp of the destination, and
 * the character's receiving postmark appears only after they have
 * read it (characterReadAt) — the postmark itself is the status.
 * In transit: paler paper + dashed route + stage + expected date.
 * No body preview: an envelope does not spoil the letter.
 */
@Composable
fun EnvelopeCard(
    letter: LetterDto,
    characterName: String,
    characterCity: String?,
    userDisplayName: String?,
    metaLine: String,
    onClick: () -> Unit,
    modifier: Modifier = Modifier
) {
    val received = letter.direction == "ai"
    val inTransit = isInTransit(letter)
    val unread = received && (letter.userReadAt ?: letter.readAt).isNullOrBlank()
    val city = characterCity?.takeIf { it.isNotBlank() }.orEmpty()
    // P2 postmark snapshots: sender/recipient places as stamped at
    // send time; older letters fall back to city / system region.
    // Character side passes its localized city so English UI never
    // shows the Chinese snapshot; user side maps its province.
    val senderPlace = localizedPlaceLabel(
        letter.senderPlace?.takeIf { it.isNotBlank() }
            ?: if (received) city else currentUserRegionLabel(),
        characterCity = if (received) city else null
    )
    val recipientPlace = localizedPlaceLabel(
        letter.recipientPlace?.takeIf { it.isNotBlank() }
            ?: if (received) currentUserRegionLabel() else city,
        characterCity = if (received) null else city
    )
    val userRegion = if (received) recipientPlace else senderPlace
    val countryCode = countryCodeForCharacterId(letter.characterId)
    val addressee = if (received) {
        userDisplayName?.takeIf { it.isNotBlank() } ?: stringResource(R.string.envelope_me)
    } else {
        characterName
    }
    val senderLine = if (received) {
        stringResource(
            R.string.envelope_from,
            listOf(characterName, city).filter { it.isNotBlank() }.joinToString(" · ")
        )
    } else {
        stringResource(
            R.string.envelope_from,
            listOf(
                userDisplayName?.takeIf { it.isNotBlank() }
                    ?: stringResource(R.string.envelope_me),
                userRegion
            ).filter { it.isNotBlank() }.joinToString(" · ")
        )
    }
    val description = listOf(
        if (received) {
            stringResource(R.string.home_letter_received, characterName)
        } else {
            stringResource(R.string.home_letter_sent, characterName)
        },
        city,
        if (unread) stringResource(R.string.envelope_unread) else "",
        metaLine
    ).filter { it.isNotBlank() }.joinToString(" · ")

    val paper = MaterialTheme.colorScheme.surface
    Box(
        modifier = modifier
            .fillMaxWidth()
            .semantics(mergeDescendants = true) { contentDescription = description }
            .background(if (inTransit) paper.copy(alpha = 0.82f) else paper)
            .border(1.dp, MaterialTheme.colorScheme.outlineVariant)
            .clickable(onClick = onClick)
    ) {
        Column(modifier = Modifier.padding(horizontal = 16.dp, vertical = 12.dp)) {
            Box(modifier = Modifier.fillMaxWidth()) {
                // Flap fold: opened letters show the crease, sealed
                // ones keep a clean top edge under the wax.
                Canvas(
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(26.dp)
                        .alpha(if (received && !unread) 0.9f else 0.45f)
                ) {
                    val line = Color.Gray.copy(alpha = 0.35f)
                    drawLine(line, Offset(0f, 0f), Offset(size.width / 2, size.height), 1.dp.toPx())
                    drawLine(line, Offset(size.width, 0f), Offset(size.width / 2, size.height), 1.dp.toPx())
                }
                Row(modifier = Modifier.fillMaxWidth()) {
                    Column(modifier = Modifier.weight(1f)) {
                        Text(
                            text = senderLine,
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                            maxLines = 2,
                            overflow = TextOverflow.Ellipsis
                        )
                        Spacer(modifier = Modifier.height(14.dp))
                        // Addressee in the sender's hand: a received
                        // envelope was addressed by the character, a
                        // sent one by the user.
                        Text(
                            text = stringResource(R.string.envelope_to, addressee),
                            style = if (received) {
                                characterHandStyle(
                                    letter.characterId, addressee, sizeSp = 22,
                                    bold = unread
                                )
                            } else {
                                userHandStyle(addressee, sizeSp = 22)
                            },
                            fontWeight = if (unread) FontWeight.Bold else FontWeight.Medium,
                            color = MaterialTheme.colorScheme.onSurface,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis
                        )
                        if (!received && city.isNotBlank()) {
                            Text(
                                text = city,
                                style = userHandStyle(city, sizeSp = 17),
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis
                            )
                        }
                    }
                    Spacer(modifier = Modifier.width(8.dp))
                    Box {
                        Stamp(characterId = letter.characterId)
                        // Sending postmark strikes across the stamp.
                        Postmark(
                            place = senderPlace,
                            dateRaw = letter.createdAt,
                            bottom = letter.senderCountry
                                ?: if (received) countryCode else "",
                            color = MaterialTheme.colorScheme.primary,
                            tilt = postmarkTilt(letter.id),
                            diameter = 62.dp,
                            modifier = Modifier.offset(x = (-34).dp, y = 14.dp)
                        )
                    }
                }
                if (unread) {
                    Box(
                        modifier = Modifier
                            .align(Alignment.TopCenter)
                            .offset(y = 16.dp)
                            .size(26.dp)
                            .clip(CircleShape)
                            .background(WaxSeal),
                        contentAlignment = Alignment.Center
                    ) {
                        Text(
                            text = stringResource(R.string.envelope_seal_initial),
                            color = Color(0xFFFFF3E8),
                            fontSize = 12.sp,
                            fontWeight = FontWeight.Bold
                        )
                    }
                }
            }
            // Receiving postmark + metadata row.
            Row(
                modifier = Modifier.fillMaxWidth(),
                verticalAlignment = Alignment.Bottom
            ) {
                Column(modifier = Modifier.weight(1f)) {
                    if (inTransit) {
                        deliveryStageText(letter, characterName, city)
                            .takeIf { it.isNotBlank() }?.let { stage ->
                                Text(
                                    text = stage,
                                    style = MaterialTheme.typography.bodyMedium,
                                    color = MaterialTheme.colorScheme.primary
                                )
                                Spacer(modifier = Modifier.height(6.dp))
                            }
                        InTransitRoute(
                            fromLabel = senderPlace,
                            toLabel = recipientPlace.ifBlank { city },
                            stage = letter.deliveryStage
                        )
                        Spacer(modifier = Modifier.height(6.dp))
                    }
                    Text(
                        text = metaLine,
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                }
                val receivingPlace: String?
                val receivingDate: String?
                val receivingBottom: String
                when {
                    received -> {
                        receivingPlace = recipientPlace
                        receivingDate = letter.createdAt
                        receivingBottom = letter.recipientCountry ?: ""
                    }
                    !letter.characterReadAt.isNullOrBlank() -> {
                        receivingPlace = recipientPlace.ifBlank { city }
                        receivingDate = letter.characterReadAt
                        receivingBottom = letter.recipientCountry ?: countryCode
                    }
                    else -> {
                        receivingPlace = null
                        receivingDate = null
                        receivingBottom = ""
                    }
                }
                if (receivingPlace != null) {
                    Spacer(modifier = Modifier.width(8.dp))
                    Postmark(
                        place = receivingPlace,
                        dateRaw = receivingDate,
                        bottom = receivingBottom,
                        color = PostmarkIndigo,
                        tilt = postmarkTilt(letter.id, salt = 1),
                        diameter = 56.dp
                    )
                }
            }
        }
    }
}

/** Ruled letter-paper background lines, aligned to the 30sp leading. */
@Composable
fun RuledPaper(modifier: Modifier = Modifier, content: @Composable () -> Unit) {
    val rule = MaterialTheme.colorScheme.outlineVariant.copy(alpha = 0.55f)
    Box(modifier = modifier) {
        Canvas(modifier = Modifier.matchParentSize()) {
            val step = 30.sp.toPx()
            var y = step
            while (y < size.height) {
                drawLine(rule, Offset(0f, y), Offset(size.width, y), 1.dp.toPx())
                y += step
            }
        }
        content()
    }
}

/** Hairline used under the letter-paper header. */
@Composable
fun PaperRule(modifier: Modifier = Modifier) {
    HorizontalDivider(modifier = modifier, color = MaterialTheme.colorScheme.outlineVariant)
}
