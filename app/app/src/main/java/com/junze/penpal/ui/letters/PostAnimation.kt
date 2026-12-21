package com.junze.penpal.ui.letters

import androidx.compose.animation.core.Animatable
import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.clipRect
import androidx.compose.ui.graphics.drawscope.withTransform
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import com.junze.penpal.R
import com.junze.penpal.ui.components.Stamp
import com.junze.penpal.ui.components.countryCodeForCharacterId
import com.junze.penpal.ui.theme.AriBlueGrey
import com.junze.penpal.ui.theme.userHandStyle
import kotlinx.coroutines.delay
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.sin

/**
 * Slowfriend P1 posting animation (plan §5.2): six shots, ~3.2s,
 * Compose-native vector drawing, no Lottie, no image assets.
 *
 * 1 收笔 pen set down · 2 折信 three-fold · 3 装封 into the envelope
 * (addressee already handwritten) · 4 封口贴票 flap + stamp ·
 * 5 投筒 into the recipient country's post box · 6 落定 settle.
 *
 * The send request runs in parallel — the animation never waits for
 * the network and never masks a failure: [failed] freezes the letter
 * as an unposted envelope on the desk with retry / back-to-draft.
 * Tap anywhere skips (the caller then waits for the send result on a
 * plain "sending" state, it does not fake arrival). Reduce-motion
 * replaces the whole sequence with a 0.3s fade. Crisis letters never
 * reach here for long: the caller cuts the overlay the moment the
 * backend returns hotlines, before any navigation.
 *
 * Post boxes borrow only shape + colour (plan §5.3): no postal logos,
 * no lettering, no real stamp artwork.
 */

enum class PostBoxKind { US, UK, CA, AU, SG, TW, HK, ARI }

fun postBoxKindForCharacter(characterId: String): PostBoxKind =
    when (countryCodeForCharacterId(characterId)) {
        "US" -> PostBoxKind.US
        "UK" -> PostBoxKind.UK
        "CA" -> PostBoxKind.CA
        "AU" -> PostBoxKind.AU
        "SG" -> PostBoxKind.SG
        "TW" -> PostBoxKind.TW
        "HK" -> PostBoxKind.HK
        else -> PostBoxKind.ARI
    }

/** Shot boundaries in ms: 400 / 700 / 600 / 600 / 600 / 300 = 3200. */
val POST_SHOT_ENDS_MS = listOf(400, 1100, 1700, 2300, 2900, 3200)
const val POST_ANIMATION_MS = 3200
const val POST_REDUCE_MOTION_MS = 300

/** 1-based shot index at [elapsedMs] (clamped to 1..6). */
fun postShotAt(elapsedMs: Int): Int {
    val idx = POST_SHOT_ENDS_MS.indexOfFirst { elapsedMs < it }
    return if (idx < 0) 6 else idx + 1
}

private fun shotProgress(elapsedMs: Float, shot: Int): Float {
    val start = if (shot <= 1) 0 else POST_SHOT_ENDS_MS[shot - 2]
    val end = POST_SHOT_ENDS_MS[shot - 1]
    return ((elapsedMs - start) / (end - start)).coerceIn(0f, 1f)
}

private fun ease(t: Float): Float = t * t * (3f - 2f * t)
private fun lerp(a: Float, b: Float, t: Float): Float = a + (b - a) * t

@Composable
fun PostingAnimation(
    characterId: String,
    characterName: String,
    characterCity: String?,
    reduceMotion: Boolean,
    failed: Boolean,
    skipped: Boolean,
    restartKey: Int,
    onSkip: () -> Unit,
    onAnimationDone: () -> Unit,
    onRetry: () -> Unit,
    onBackToDraft: () -> Unit,
    failedMessage: String? = null,
    modifier: Modifier = Modifier
) {
    val progress = remember(restartKey) { Animatable(0f) }
    var fadeIn by remember(restartKey) { mutableStateOf(0f) }

    LaunchedEffect(restartKey, reduceMotion, failed) {
        if (failed) return@LaunchedEffect
        if (reduceMotion) {
            // 0.3s fade in, hold the settled envelope, report done.
            val start = System.currentTimeMillis()
            while (true) {
                val t = (System.currentTimeMillis() - start) / POST_REDUCE_MOTION_MS.toFloat()
                fadeIn = t.coerceIn(0f, 1f)
                if (t >= 1f) break
                delay(16)
            }
            onAnimationDone()
        } else {
            progress.snapTo(0f)
            progress.animateTo(
                1f,
                animationSpec = tween(POST_ANIMATION_MS, easing = LinearEasing)
            )
            onAnimationDone()
        }
    }

    val paper = MaterialTheme.colorScheme.background
    val sheet = MaterialTheme.colorScheme.surface
    val ink = MaterialTheme.colorScheme.onSurface
    val muted = MaterialTheme.colorScheme.onSurfaceVariant
    val accent = MaterialTheme.colorScheme.primary
    val kind = postBoxKindForCharacter(characterId)
    val elapsed = progress.value * POST_ANIMATION_MS

    Box(
        modifier = modifier
            .fillMaxSize()
            .background(paper)
            .clickable(enabled = !failed && !skipped) { onSkip() }
    ) {
        when {
            failed -> {
                // Unposted envelope left on the desk — the failure is
                // shown, never papered over by the animation.
                Column(
                    modifier = Modifier
                        .fillMaxSize()
                        .padding(32.dp),
                    horizontalAlignment = Alignment.CenterHorizontally,
                    verticalArrangement = Arrangement.Center
                ) {
                    Canvas(modifier = Modifier.size(width = 240.dp, height = 150.dp)) {
                        drawEnvelope(
                            cx = size.width / 2, cy = size.height / 2,
                            w = size.width * 0.92f, h = size.height * 0.82f,
                            sheet = sheet, ink = ink, accent = accent,
                            flapClosed = 1f, stampScale = 1f,
                            stampColor = stampGround(characterId), tiltDeg = -2f
                        )
                    }
                    Spacer(modifier = Modifier.height(20.dp))
                    Text(
                        text = stringResource(R.string.post_failed_title),
                        style = MaterialTheme.typography.headlineSmall,
                        textAlign = TextAlign.Center
                    )
                    Spacer(modifier = Modifier.height(8.dp))
                    Text(
                        text = failedMessage
                            ?: stringResource(R.string.post_failed_body),
                        style = MaterialTheme.typography.bodyLarge,
                        color = muted,
                        textAlign = TextAlign.Center
                    )
                    Spacer(modifier = Modifier.height(24.dp))
                    Button(
                        onClick = onRetry,
                        modifier = Modifier.fillMaxWidth().height(48.dp)
                    ) {
                        Text(text = stringResource(R.string.post_retry))
                    }
                    Spacer(modifier = Modifier.height(12.dp))
                    OutlinedButton(
                        onClick = onBackToDraft,
                        modifier = Modifier.fillMaxWidth().height(48.dp)
                    ) {
                        Text(text = stringResource(R.string.post_back_to_draft))
                    }
                }
            }
            skipped -> {
                // Skipped the show, still waiting on the network:
                // a plain sending state, no fake arrival.
                Column(
                    modifier = Modifier.fillMaxSize(),
                    horizontalAlignment = Alignment.CenterHorizontally,
                    verticalArrangement = Arrangement.Center
                ) {
                    CircularProgressIndicator()
                    Spacer(modifier = Modifier.height(16.dp))
                    Text(
                        text = stringResource(R.string.letter_sending),
                        style = MaterialTheme.typography.bodyLarge,
                        color = muted
                    )
                }
            }
            reduceMotion -> {
                Column(
                    modifier = Modifier
                        .fillMaxSize()
                        .alpha(fadeIn),
                    horizontalAlignment = Alignment.CenterHorizontally,
                    verticalArrangement = Arrangement.Center
                ) {
                    Box(contentAlignment = Alignment.Center) {
                        Canvas(modifier = Modifier.size(width = 260.dp, height = 160.dp)) {
                            drawEnvelope(
                                cx = size.width / 2, cy = size.height / 2,
                                w = size.width * 0.92f, h = size.height * 0.82f,
                                sheet = sheet, ink = ink, accent = accent,
                                flapClosed = 1f, stampScale = 1f,
                                stampColor = stampGround(characterId), tiltDeg = 0f
                            )
                        }
                        Stamp(
                            characterId = characterId,
                            modifier = Modifier.offset(x = 88.dp, y = (-42).dp)
                        )
                    }
                    Spacer(modifier = Modifier.height(20.dp))
                    Text(
                        text = stringResource(R.string.post_on_the_way),
                        style = MaterialTheme.typography.bodyLarge,
                        color = muted
                    )
                }
            }
            else -> {
                BoxWithConstraints(modifier = Modifier.fillMaxSize()) {
                    Canvas(modifier = Modifier.fillMaxSize()) {
                        drawPostingScene(
                            elapsedMs = elapsed,
                            kind = kind,
                            characterId = characterId,
                            sheet = sheet, ink = ink, muted = muted, accent = accent
                        )
                    }
                    // Handwritten addressee rides the envelope from
                    // shot 3 until it slips into the box in shot 5.
                    val addrAlpha = when {
                        elapsed < 1100f -> 0f
                        elapsed < 1400f -> (elapsed - 1100f) / 300f
                        elapsed < 2600f -> 1f
                        elapsed < 2900f -> 1f - (elapsed - 2600f) / 300f
                        else -> 0f
                    }
                    if (addrAlpha > 0f) {
                        val t5 = ease(shotProgress(elapsed, 5))
                        val xOff = lerp(0f, maxWidth.value * 0.06f, t5)
                        val yOff = lerp(0f, -maxHeight.value * 0.10f, t5)
                        Column(
                            modifier = Modifier
                                .align(Alignment.Center)
                                .offset(x = (-70 + xOff).dp, y = (-6 + yOff).dp)
                                .alpha(addrAlpha)
                        ) {
                            Text(
                                text = characterName,
                                style = userHandStyle(characterName, sizeSp = 24),
                                color = ink
                            )
                            characterCity?.takeIf { it.isNotBlank() }?.let { city ->
                                Text(
                                    text = city,
                                    style = userHandStyle(city, sizeSp = 18),
                                    color = muted
                                )
                            }
                        }
                    }
                    Text(
                        text = stringResource(R.string.post_skip),
                        style = MaterialTheme.typography.bodySmall,
                        color = muted,
                        modifier = Modifier
                            .align(Alignment.BottomCenter)
                            .padding(bottom = 28.dp)
                            .alpha(if (elapsed < 2900f) 0.85f else 0f)
                    )
                }
            }
        }
    }
}

private fun stampGround(characterId: String): Color =
    com.junze.penpal.ui.theme.stampColorForCountry(countryCodeForCharacterId(characterId))

/** The six shots, drawn in one canvas from the elapsed time. */
private fun DrawScope.drawPostingScene(
    elapsedMs: Float,
    kind: PostBoxKind,
    characterId: String,
    sheet: Color,
    ink: Color,
    muted: Color,
    accent: Color
) {
    val w = size.width
    val h = size.height
    val cx = w / 2
    val cy = h * 0.46f
    val shot = postShotAt(elapsedMs.toInt())

    // Desk line.
    drawLine(
        muted.copy(alpha = 0.35f),
        Offset(w * 0.08f, h * 0.78f), Offset(w * 0.92f, h * 0.78f),
        strokeWidth = 1.5.dp.toPx()
    )

    when (shot) {
        1, 2 -> {
            // Letter sheet; shot 2 folds top and bottom thirds in.
            val t1 = ease(shotProgress(elapsedMs, 1))
            val t2 = if (shot == 2) ease(shotProgress(elapsedMs, 2)) else 0f
            val sheetW = w * 0.62f
            val fullH = h * 0.52f
            val sheetH = fullH * (1f - 0.62f * t2)
            val top = cy - sheetH / 2
            drawRect(sheet, Offset(cx - sheetW / 2, top), Size(sheetW, sheetH))
            drawRect(
                muted.copy(alpha = 0.5f), Offset(cx - sheetW / 2, top),
                Size(sheetW, sheetH), style = Stroke(1.dp.toPx())
            )
            // Written lines; the last line completes in shot 1.
            val lines = 7
            for (i in 0 until lines) {
                val y = top + sheetH * (0.14f + 0.11f * i)
                if (y > top + sheetH - 6.dp.toPx()) break
                val frac = if (i == lines - 1 && shot == 1) t1 else 1f
                val indent = if (i == 0) sheetW * 0.16f else sheetW * 0.10f
                drawLine(
                    ink.copy(alpha = 0.55f),
                    Offset(cx - sheetW / 2 + indent, y),
                    Offset(cx - sheetW / 2 + indent + (sheetW * 0.78f - indent) * frac, y),
                    strokeWidth = 2.dp.toPx()
                )
            }
            if (t2 > 0f) {
                // Fold creases + shading of the folded thirds.
                val crease1 = cy - sheetH / 6
                val crease2 = cy + sheetH / 6
                drawRect(
                    ink.copy(alpha = 0.07f * t2),
                    Offset(cx - sheetW / 2, top), Size(sheetW, crease1 - top)
                )
                drawRect(
                    ink.copy(alpha = 0.10f * t2),
                    Offset(cx - sheetW / 2, crease2), Size(sheetW, top + sheetH - crease2)
                )
                drawLine(muted.copy(alpha = 0.6f), Offset(cx - sheetW / 2, crease1),
                    Offset(cx + sheetW / 2, crease1), 1.dp.toPx())
                drawLine(muted.copy(alpha = 0.6f), Offset(cx - sheetW / 2, crease2),
                    Offset(cx + sheetW / 2, crease2), 1.dp.toPx())
            }
            if (shot == 1) {
                // Fountain pen set down beside the last line.
                val penX = lerp(cx + sheetW * 0.18f, cx + sheetW * 0.52f, t1)
                val penY = lerp(cy + sheetH * 0.30f, cy + sheetH * 0.38f, t1)
                drawPen(penX, penY, ink, accent)
            }
        }
        3, 4 -> {
            val t3 = ease(shotProgress(elapsedMs, 3))
            val t4 = if (shot == 4) ease(shotProgress(elapsedMs, 4)) else 0f
            val envW = w * 0.78f
            val envH = envW * 0.52f
            val envCy = lerp(h * 0.72f, cy, if (shot == 3) t3 else 1f)
            // Folded letter slides down into the envelope (shot 3).
            if (shot == 3) {
                val paperW = envW * 0.80f
                val paperH = envH * 0.55f
                val paperCy = lerp(envCy - envH * 0.85f, envCy - envH * 0.05f, t3)
                drawRect(sheet, Offset(cx - paperW / 2, paperCy - paperH / 2),
                    Size(paperW, paperH))
                drawRect(muted.copy(alpha = 0.5f),
                    Offset(cx - paperW / 2, paperCy - paperH / 2),
                    Size(paperW, paperH), style = Stroke(1.dp.toPx()))
                for (i in 0 until 3) {
                    val y = paperCy - paperH * 0.28f + i * paperH * 0.28f
                    drawLine(ink.copy(alpha = 0.5f),
                        Offset(cx - paperW * 0.36f, y), Offset(cx + paperW * 0.36f, y),
                        2.dp.toPx())
                }
            }
            drawEnvelope(
                cx = cx, cy = envCy, w = envW, h = envH,
                sheet = sheet, ink = ink, accent = accent,
                flapClosed = t4,
                stampScale = if (shot == 4) ease(((t4 - 0.35f) / 0.65f).coerceIn(0f, 1f)) else 0f,
                stampColor = stampGround(characterId), tiltDeg = 0f
            )
            if (shot == 4 && t4 > 0.8f) {
                // Fingertip press on the stamp: a soft ring settles.
                val r = lerp(26.dp.toPx(), 15.dp.toPx(), (t4 - 0.8f) / 0.2f)
                drawCircle(
                    accent.copy(alpha = 0.35f), r,
                    Offset(cx + envW / 2 - 34.dp.toPx(), envCy - envH / 2 + 34.dp.toPx()),
                    style = Stroke(2.dp.toPx())
                )
            }
        }
        5, 6 -> {
            val t5 = ease(shotProgress(elapsedMs, 5))
            val t6 = if (shot == 6) shotProgress(elapsedMs, 6) else 0f
            // Settle: tiny damped shake of the box in shot 6.
            val shake = if (shot == 6) {
                sin(t6 * PI * 4).toFloat() * (1f - t6) * 3.dp.toPx()
            } else {
                0f
            }
            val slot = drawPostBox(kind, cx + shake, h * 0.78f, w, h, ink, muted)
            if (kind == PostBoxKind.ARI) {
                // Envelope dissolves into light points in the star chart.
                val envW = w * 0.66f * (1f - 0.55f * t5)
                val envH = envW * 0.52f
                if (t5 < 0.85f) {
                    drawEnvelope(
                        cx = cx, cy = lerp(cy, slot.y, t5), w = envW, h = envH,
                        sheet = sheet.copy(alpha = 1f - t5), ink = ink.copy(alpha = 1f - t5),
                        accent = accent.copy(alpha = 1f - t5),
                        flapClosed = 1f, stampScale = 1f,
                        stampColor = AriBlueGrey.copy(alpha = 1f - t5), tiltDeg = -4f * t5
                    )
                }
                for (i in 0 until 14) {
                    val ang = i * (2 * PI / 14)
                    val dist = (10 + 90 * t5).dp.toPx() * (0.5f + (i % 5) * 0.16f)
                    val px = slot.x + cos(ang).toFloat() * dist
                    val py = slot.y + sin(ang).toFloat() * dist * 0.7f
                    drawCircle(
                        AriBlueGrey.copy(alpha = (0.25f + 0.75f * t5) * (1f - t6 * 0.5f)),
                        (2 + i % 3).dp.toPx(), Offset(px, py)
                    )
                }
            } else if (shot == 5) {
                // Envelope travels to the slot and slips in (clipped
                // by shrinking + sinking behind the box front).
                val envW = w * 0.72f * (1f - 0.38f * t5)
                val envH = envW * 0.52f
                val envCx = lerp(cx, slot.x, t5)
                val envCy = lerp(cy - h * 0.16f, slot.y - envH * 0.10f, t5)
                val sink = ((t5 - 0.72f) / 0.28f).coerceIn(0f, 1f)
                withTransform({
                    clipRect(
                        left = 0f, top = 0f, right = w,
                        bottom = slot.y + envH * (0.5f - 0.5f * sink)
                    )
                }) {
                    drawEnvelope(
                        cx = envCx, cy = envCy + sink * envH * 0.4f,
                        w = envW, h = envH,
                        sheet = sheet, ink = ink, accent = accent,
                        flapClosed = 1f, stampScale = 1f,
                        stampColor = stampGround(characterId), tiltDeg = -3f * t5
                    )
                }
                // Redraw the box front lip over the sinking envelope.
                drawRect(
                    postBoxColor(kind),
                    Offset(slot.x - 52.dp.toPx(), slot.y - 4.dp.toPx()),
                    Size(104.dp.toPx(), 10.dp.toPx())
                )
            }
            if (shot == 6 && kind != PostBoxKind.ARI) {
                // A soft ring at the slot: posted.
                drawCircle(
                    accent.copy(alpha = 0.45f * (1f - t6)),
                    lerp(10.dp.toPx(), 34.dp.toPx(), t6),
                    slot, style = Stroke(2.dp.toPx())
                )
            }
        }
    }
}

private fun DrawScope.drawPen(x: Float, y: Float, ink: Color, accent: Color) {
    withTransform({ rotate(-32f, Offset(x, y)) }) {
        val len = 92.dp.toPx()
        val thick = 7.dp.toPx()
        drawRoundRect(
            ink.copy(alpha = 0.85f),
            topLeft = Offset(x, y - thick / 2),
            size = Size(len, thick),
            cornerRadius = CornerRadius(thick / 2, thick / 2)
        )
        // Nib.
        val nib = Path().apply {
            moveTo(x - 14.dp.toPx(), y)
            lineTo(x, y - thick / 2)
            lineTo(x, y + thick / 2)
            close()
        }
        drawPath(nib, accent)
        drawCircle(accent, 2.5.dp.toPx(), Offset(x - 4.dp.toPx(), y))
    }
}

private fun DrawScope.drawEnvelope(
    cx: Float,
    cy: Float,
    w: Float,
    h: Float,
    sheet: Color,
    ink: Color,
    accent: Color,
    flapClosed: Float,
    stampScale: Float,
    stampColor: Color,
    tiltDeg: Float
) {
    withTransform({ rotate(tiltDeg, Offset(cx, cy)) }) {
        val left = cx - w / 2
        val top = cy - h / 2
        drawRect(sheet, Offset(left, top), Size(w, h))
        drawRect(ink.copy(alpha = 0.45f), Offset(left, top), Size(w, h),
            style = Stroke(1.2.dp.toPx()))
        // Side + bottom folds.
        val fold = ink.copy(alpha = 0.28f)
        drawLine(fold, Offset(left, top + h), Offset(cx - w * 0.12f, cy + h * 0.06f), 1.dp.toPx())
        drawLine(fold, Offset(left + w, top + h), Offset(cx + w * 0.12f, cy + h * 0.06f), 1.dp.toPx())
        // Flap: open (pointing up) -> closed (pointing down).
        val flapTipY = lerp(top - h * 0.42f, cy + h * 0.10f, flapClosed)
        val flap = Path().apply {
            moveTo(left, top)
            lineTo(left + w, top)
            lineTo(cx, flapTipY)
            close()
        }
        drawPath(flap, sheet.copy(alpha = sheet.alpha))
        drawPath(flap, ink.copy(alpha = 0.45f), style = Stroke(1.2.dp.toPx()))
        if (flapClosed > 0.9f) {
            // Wax seal dot where the flap lands.
            drawCircle(accent.copy(alpha = 0.9f), 9.dp.toPx(),
                Offset(cx, cy + h * 0.10f))
        }
        if (stampScale > 0f) {
            val sw = 40.dp.toPx() * stampScale
            val sh = 50.dp.toPx() * stampScale
            val sx = left + w - sw - 12.dp.toPx()
            val sy = top + 10.dp.toPx()
            drawRect(stampColor, Offset(sx, sy), Size(sw, sh))
            drawRect(Color.White.copy(alpha = 0.75f),
                Offset(sx + 4.dp.toPx(), sy + 4.dp.toPx()),
                Size(sw - 8.dp.toPx(), sh - 8.dp.toPx()),
                style = Stroke(1.dp.toPx()))
            drawCircle(Color.White.copy(alpha = 0.9f), 5.dp.toPx() * stampScale,
                Offset(sx + sw / 2, sy + sh * 0.38f))
        }
    }
}

fun postBoxColor(kind: PostBoxKind): Color = when (kind) {
    PostBoxKind.US -> Color(0xFF27436E)          // blue collection box
    PostBoxKind.UK -> Color(0xFFB0271F)          // red pillar box
    PostBoxKind.CA -> Color(0xFFC0392B)          // red box
    PostBoxKind.AU -> Color(0xFFC0392B)          // red (not express yellow)
    PostBoxKind.SG -> Color(0xFFB23A2A)          // red box
    PostBoxKind.TW -> Color(0xFF2E7D4F)          // green ordinary box
    PostBoxKind.HK -> Color(0xFF2E7D4F)          // green box
    PostBoxKind.ARI -> AriBlueGrey
}

/**
 * Draws the recipient country's post box standing on [groundY];
 * returns the slot centre the envelope travels to. Shape + colour
 * only — no postal logos or lettering.
 */
private fun DrawScope.drawPostBox(
    kind: PostBoxKind,
    cx: Float,
    groundY: Float,
    w: Float,
    h: Float,
    ink: Color,
    muted: Color
): Offset {
    val color = postBoxColor(kind)
    val dark = color.copy(alpha = 0.82f)
    val slotColor = Color(0xFF1E1B16)
    fun slot(x: Float, y: Float, width: Float = 92.dp.toPx()): Offset {
        drawRoundRect(
            slotColor,
            topLeft = Offset(x - width / 2, y - 5.dp.toPx()),
            size = Size(width, 10.dp.toPx()),
            cornerRadius = CornerRadius(5.dp.toPx(), 5.dp.toPx())
        )
        return Offset(x, y)
    }
    return when (kind) {
        PostBoxKind.US -> {
            // Blue square collection box on legs, slot under a flap.
            val bw = w * 0.52f
            val bh = h * 0.34f
            val top = groundY - bh - 26.dp.toPx()
            drawRect(dark, Offset(cx - bw / 2 + 14.dp.toPx(), groundY - 26.dp.toPx()),
                Size(10.dp.toPx(), 26.dp.toPx()))
            drawRect(dark, Offset(cx + bw / 2 - 24.dp.toPx(), groundY - 26.dp.toPx()),
                Size(10.dp.toPx(), 26.dp.toPx()))
            drawRoundRect(color, Offset(cx - bw / 2, top), Size(bw, bh),
                CornerRadius(10.dp.toPx(), 10.dp.toPx()))
            drawRect(dark, Offset(cx - bw / 2, top + bh * 0.30f), Size(bw, 3.dp.toPx()))
            slot(cx, top + bh * 0.20f, bw * 0.62f)
        }
        PostBoxKind.UK -> {
            // Red pillar box: domed cap, black slot band, plinth.
            val bw = w * 0.34f
            val bh = h * 0.44f
            val top = groundY - bh
            drawRoundRect(color, Offset(cx - bw / 2, top + 22.dp.toPx()),
                Size(bw, bh - 22.dp.toPx()), CornerRadius(bw * 0.16f, bw * 0.16f))
            drawArc(color, 180f, 180f, true,
                Offset(cx - bw / 2, top), Size(bw, 52.dp.toPx()))
            drawRect(dark, Offset(cx - bw / 2 - 6.dp.toPx(), groundY - 14.dp.toPx()),
                Size(bw + 12.dp.toPx(), 14.dp.toPx()))
            slot(cx, top + bh * 0.24f, bw * 0.66f)
        }
        PostBoxKind.CA -> {
            // Red box with a slanted top.
            val bw = w * 0.52f
            val bh = h * 0.36f
            val top = groundY - bh
            val body = Path().apply {
                moveTo(cx - bw / 2, groundY)
                lineTo(cx - bw / 2, top + bh * 0.22f)
                lineTo(cx + bw / 2, top)
                lineTo(cx + bw / 2, groundY)
                close()
            }
            drawPath(body, color)
            drawRect(dark, Offset(cx - bw / 2, groundY - 12.dp.toPx()),
                Size(bw, 12.dp.toPx()))
            slot(cx, top + bh * 0.26f, bw * 0.58f)
        }
        PostBoxKind.AU, PostBoxKind.SG -> {
            // Red street posting box, gently curved top.
            val bw = if (kind == PostBoxKind.AU) w * 0.46f else w * 0.40f
            val bh = h * 0.40f
            val top = groundY - bh
            drawRoundRect(color, Offset(cx - bw / 2, top + 16.dp.toPx()),
                Size(bw, bh - 16.dp.toPx()), CornerRadius(14.dp.toPx(), 14.dp.toPx()))
            drawArc(color, 180f, 180f, true,
                Offset(cx - bw / 2, top), Size(bw, 36.dp.toPx()))
            drawRect(dark, Offset(cx - bw / 2, groundY - 12.dp.toPx()),
                Size(bw, 12.dp.toPx()))
            slot(cx, top + bh * 0.22f, bw * 0.62f)
        }
        PostBoxKind.TW -> {
            // Green (ordinary) + red (express) pair; we post green.
            val bw = w * 0.34f
            val bh = h * 0.40f
            val top = groundY - bh
            val greenCx = cx - bw * 0.54f
            val redCx = cx + bw * 0.54f
            drawRoundRect(Color(0xFFC0392B), Offset(redCx - bw / 2, top),
                Size(bw, bh), CornerRadius(8.dp.toPx(), 8.dp.toPx()))
            slot(redCx, top + bh * 0.20f, bw * 0.62f)
            drawRoundRect(color, Offset(greenCx - bw / 2, top),
                Size(bw, bh), CornerRadius(8.dp.toPx(), 8.dp.toPx()))
            slot(greenCx, top + bh * 0.20f, bw * 0.62f)
        }
        PostBoxKind.HK -> {
            // Green cylindrical box.
            val bw = w * 0.36f
            val bh = h * 0.42f
            val top = groundY - bh
            drawRoundRect(color, Offset(cx - bw / 2, top + 18.dp.toPx()),
                Size(bw, bh - 18.dp.toPx()), CornerRadius(bw * 0.20f, bw * 0.20f))
            drawArc(color, 180f, 180f, true,
                Offset(cx - bw / 2, top), Size(bw, 40.dp.toPx()))
            drawRect(dark, Offset(cx - bw / 2 - 5.dp.toPx(), groundY - 12.dp.toPx()),
                Size(bw + 10.dp.toPx(), 12.dp.toPx()))
            slot(cx, top + bh * 0.24f, bw * 0.64f)
        }
        PostBoxKind.ARI -> {
            // No box: a small star chart the letter dissolves into.
            val cyStar = groundY - h * 0.30f
            val stars = listOf(
                0.0f to 0.0f, -0.16f to -0.10f, 0.14f to -0.14f,
                -0.10f to 0.12f, 0.18f to 0.08f, 0.02f to -0.20f,
                -0.22f to 0.02f, 0.24f to -0.04f
            )
            val pts = stars.map { (dx, dy) -> Offset(cx + dx * w, cyStar + dy * h) }
            for (i in 0 until pts.size - 1) {
                drawLine(AriBlueGrey.copy(alpha = 0.45f), pts[i], pts[i + 1], 1.dp.toPx())
            }
            pts.forEachIndexed { i, p ->
                drawCircle(AriBlueGrey.copy(alpha = 0.9f),
                    (2.5f + (i % 3)).dp.toPx(), p)
            }
            Offset(cx, cyStar)
        }
    }
}
