package com.junze.penpal.ui.letters

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.Lock
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.rotate
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import coil.compose.AsyncImage
import coil.request.ImageRequest
import com.junze.penpal.R
import com.junze.penpal.data.api.ApiClient
import com.junze.penpal.data.api.CharacterDto
import com.junze.penpal.data.api.CharacterPhotoDto
import com.junze.penpal.data.api.CrisisResourceDto
import com.junze.penpal.data.api.LetterDto
import com.junze.penpal.data.api.UnlocksDto
import com.junze.penpal.data.prefs.SettingsStore
import com.junze.penpal.data.repository.MAX_LETTER_CHARS
import com.junze.penpal.data.repository.PenpalRepository
import com.junze.penpal.ui.components.EmptyBox
import com.junze.penpal.ui.components.PaperCard
import com.junze.penpal.ui.components.PaperSectionTitle
import com.junze.penpal.ui.components.PostmarkLabel
import com.junze.penpal.ui.components.Notice
import com.junze.penpal.ui.components.SessionExpiredException
import com.junze.penpal.ui.components.InTransitRoute
import com.junze.penpal.ui.components.PaperRule
import com.junze.penpal.ui.components.Postmark
import com.junze.penpal.ui.components.RuledPaper
import com.junze.penpal.ui.components.countryCodeForCharacterId
import com.junze.penpal.ui.components.currentUserRegionLabel
import com.junze.penpal.ui.components.expectedArrivalText
import com.junze.penpal.ui.components.expectedReplyText
import com.junze.penpal.ui.components.formatDateShanghai
import com.junze.penpal.ui.components.isInTransit
import com.junze.penpal.ui.components.postmarkTilt
import com.junze.penpal.ui.components.formatDateTimeShanghai
import com.junze.penpal.ui.components.noticeAndCrisisResources
import com.junze.penpal.ui.components.userNotice
import com.junze.penpal.ui.home.letterReadLine
import com.junze.penpal.ui.theme.LetterBodyStyle
import com.junze.penpal.ui.theme.PhotoPaperWhite
import com.junze.penpal.ui.theme.SignatureStyle
import com.junze.penpal.ui.theme.PenpalSpacing
import java.util.Locale
import retrofit2.HttpException
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.launch

// ---------- Characters ----------

class CharactersViewModel(
    private val repository: PenpalRepository,
    private val settings: SettingsStore
) : ViewModel() {

    val characters: StateFlow<List<CharacterDto>> = repository.characters
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), emptyList())

    /** Null = no email account yet: the screen shows the browse-only
     * status ("未注册、仅浏览") instead of any age wording. */
    val accountEmail: StateFlow<String?> = settings.accountEmail
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), null)

    private val _isLoading = MutableStateFlow(false)
    val isLoading: StateFlow<Boolean> = _isLoading

    /**
     * One-off notice for the thread screen (e.g. "letter sent" after a
     * send that lands back on this character's thread). The thread
     * screen's snackbar consumes and clears it, so it never repeats on
     * a later visit. (Kept separate from the persistent characters-load
     * error state below, which is a different channel.)
     */
    private val _notice = MutableStateFlow<Notice?>(null)
    val notice: StateFlow<Notice?> = _notice

    /**
     * Last characters-load failure, kept (not just a transient
     * snackbar). While set, the screen shows the error with a retry
     * action — and keeps any cached characters visible. It must
     * never silently show "no pen pals" when the load actually
     * failed, and a failed load must never be blamed on the network
     * when the server (or the session) is the problem: the notice
     * text comes from the failure itself (no connection ->
     * "server unreachable", HTTP failure -> the backend code's
     * text, 401 -> session expired). Cleared on the next refresh
     * attempt / success.
     */
    private val _charactersError = MutableStateFlow<Notice?>(null)
    val charactersError: StateFlow<Notice?> = _charactersError

    /** True when the characters error is a dead session (sign in again). */
    private val _charactersErrorSessionExpired = MutableStateFlow(false)
    val charactersErrorSessionExpired: StateFlow<Boolean> = _charactersErrorSessionExpired

    /**
     * Unlock progress from GET /unlocks (points / referral count /
     * thresholds / entitled ids). Best-effort: a failed fetch leaves
     * the last good value (null = never loaded), and locked cards
     * then fall back to the static "coming soon" copy instead of
     * inventing progress. Fetched on every refresh so the list's
     * unlock copy tracks the real balance.
     */
    private val _unlocks = MutableStateFlow<UnlocksDto?>(null)
    val unlocks: StateFlow<UnlocksDto?> = _unlocks

    init {
        refresh()
    }

    fun refresh() {
        viewModelScope.launch {
            _isLoading.value = true
            _charactersError.value = null
            _charactersErrorSessionExpired.value = false
            repository.getUnlocks().onSuccess { _unlocks.value = it }
            repository.refreshCharacters()
                .onSuccess {
                    _charactersError.value = null
                    _charactersErrorSessionExpired.value = false
                }
                .onFailure {
                    _charactersError.value = it.userNotice()
                    _charactersErrorSessionExpired.value = it is SessionExpiredException ||
                        (it is HttpException && it.code() == 401)
                }
            _isLoading.value = false
        }
    }

    fun thread(characterId: String) = repository.lettersForCharacter(characterId)

    suspend fun loadCharacter(characterId: String): CharacterDto? {
        refresh()
        return repository.getCharacter(characterId)
    }

    fun clearNotice() {
        _notice.value = null
    }

    /**
     * One-off notice for the thread screen (e.g. "letter sent" after a
     * send that lands back on this character's thread). The thread
     * screen's snackbar consumes and clears it, so it never repeats on
     * a later visit.
     */
    fun showNotice(notice: Notice) {
        _notice.value = notice
    }
}

// ---------- Locked characters (15 of the 21) ----------

/**
 * Unlock order for locked characters, matching the backend
 * (backend/app/characters.py UNLOCK_ORDER, database.evaluate_unlocks).
 * Entitlement = points unlocks (100 -> 1, 300 -> another 1) +
 * referral unlocks (1 / 10 / 30 / 40 / 50 referrals -> 1..5), so at
 * most 7 characters can ever be earned: US02–UK03 (the first 7
 * below). CA02–HK01 have no unlock path yet and are always "coming
 * soon" — never invent one. The other 6 (US01, UK01, CA01, AU01,
 * SG01, AI01) are unlocked by default and never appear here.
 */
val UNLOCK_ORDER = listOf(
    "US02", "US03", "US04", "US05", "US06", "UK02", "UK03", "CA02",
    "CA03", "AU02", "AU03", "SG02", "TW01", "TW02", "HK01"
)

/** How many locked characters an unlock path can ever grant (2 points + 5 referral). */
const val MAX_EARNABLE_UNLOCKS = 7

/** Fallback thresholds when GET /unlocks omits them (the server's own defaults). */
val DEFAULT_POINTS_THRESHOLDS = listOf(100, 300)
val DEFAULT_REFERRAL_MILESTONES = listOf(1, 10, 30, 40, 50)

enum class UnlockHintKind { POINTS, REFERRALS, QUEUE, COMING_SOON }

/**
 * What a locked card / detail page tells the user. [remaining] is the
 * points / people still needed (POINTS / REFERRALS) or the pen pals
 * still ahead in the queue (QUEUE); unused for COMING_SOON.
 */
data class UnlockHint(val kind: UnlockHintKind, val remaining: Int = 0)

/**
 * The unlock copy for one locked character, from GET /unlocks data.
 * - Next in line (US02–UK03, first not yet entitled): progress on the
 *   nearer of the two paths that would grant the next unlock — the
 *   smaller remaining count wins, ties go to points.
 * - Further back in the queue: how many pen pals are still ahead.
 * - CA02–HK01, or no unlocks data at all: static "coming soon".
 * Never called for unlocked characters; an id outside the unlock
 * order also falls back to "coming soon".
 */
fun unlockHintFor(characterId: String, unlocks: UnlocksDto?): UnlockHint {
    val index = UNLOCK_ORDER.indexOf(characterId)
    if (index < 0 || index >= MAX_EARNABLE_UNLOCKS) return UnlockHint(UnlockHintKind.COMING_SOON)
    if (unlocks == null) return UnlockHint(UnlockHintKind.COMING_SOON)
    val entitled = unlocks.entitledCharacterIds?.size
        ?: ((unlocks.pointsUnlocks ?: 0) + (unlocks.referralUnlocks ?: 0))
    if (index < entitled) return UnlockHint(UnlockHintKind.COMING_SOON)
    if (index > entitled) return UnlockHint(UnlockHintKind.QUEUE, index - entitled)
    // Next in line: nearest remaining milestone on either path.
    val pointsThresholds = unlocks.thresholds?.get("points")
        ?.filter { it > 0 }?.sorted()?.takeIf { it.isNotEmpty() }
        ?: DEFAULT_POINTS_THRESHOLDS
    val referralMilestones = unlocks.thresholds?.get("referrals")
        ?.filter { it > 0 }?.sorted()?.takeIf { it.isNotEmpty() }
        ?: DEFAULT_REFERRAL_MILESTONES
    val pointsRemaining = unlocks.points?.let { points ->
        pointsThresholds.firstOrNull { it > points }?.minus(points)
    }
    val referralsRemaining = unlocks.referralCount?.let { refs ->
        referralMilestones.firstOrNull { it > refs }?.minus(refs)
    }
    return when {
        pointsRemaining != null && referralsRemaining != null ->
            if (pointsRemaining <= referralsRemaining) {
                UnlockHint(UnlockHintKind.POINTS, pointsRemaining)
            } else {
                UnlockHint(UnlockHintKind.REFERRALS, referralsRemaining)
            }
        pointsRemaining != null -> UnlockHint(UnlockHintKind.POINTS, pointsRemaining)
        referralsRemaining != null -> UnlockHint(UnlockHintKind.REFERRALS, referralsRemaining)
        else -> UnlockHint(UnlockHintKind.COMING_SOON)
    }
}

/**
 * Archive order of the 21 characters, matching the backend seed
 * (characters.py CHARACTERS). Ids do not sort into this order
 * alphabetically (AI01 would come first), so the order is explicit;
 * Ari (AI01) is last. Unknown ids sort after the known cast, by id.
 */
val CHARACTER_ARCHIVE_ORDER = listOf(
    "US01", "US02", "US03", "US04", "US05", "US06",
    "UK01", "UK02", "UK03", "CA01", "CA02", "CA03",
    "AU01", "AU02", "AU03", "SG01", "SG02",
    "TW01", "TW02", "HK01", "AI01"
)

/**
 * Dating-page order: archive order, unlocked and locked together.
 * The order never reshuffles as characters unlock, so a person is
 * always found in the same place; the locked state is shown on the
 * card instead of moving people around. (The backend list endpoint
 * already returns archive order, or region-weighted order with
 * ?region=XX; this only guards the cached Room order.)
 */
fun sortCharactersForDating(characters: List<CharacterDto>): List<CharacterDto> =
    characters.sortedWith(
        compareBy(
            { CHARACTER_ARCHIVE_ORDER.indexOf(it.id).takeIf { i -> i >= 0 }
                ?: CHARACTER_ARCHIVE_ORDER.size },
            { it.id }
        )
    )

/** The write entry is open only for an unlocked character AND a
 * registered (email) account — either gate alone keeps it shut. */
fun canWriteToCharacter(character: CharacterDto, isRegistered: Boolean): Boolean =
    character.unlocked && isRegistered

/** Localised copy for an [UnlockHint] (used on locked cards and on the
 * locked detail page's disabled write entry). */
@Composable
fun unlockHintText(hint: UnlockHint): String = when (hint.kind) {
    UnlockHintKind.POINTS -> stringResource(R.string.character_unlock_points, hint.remaining)
    UnlockHintKind.REFERRALS -> stringResource(R.string.character_unlock_referrals, hint.remaining)
    UnlockHintKind.QUEUE -> stringResource(R.string.character_unlock_queue, hint.remaining)
    UnlockHintKind.COMING_SOON -> stringResource(R.string.character_coming_soon)
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun CharactersScreen(
    viewModel: CharactersViewModel,
    onCharacterClick: (String) -> Unit,
    onLoginClick: () -> Unit = {}
) {
    val characters by viewModel.characters.collectAsState()
    val accountEmail by viewModel.accountEmail.collectAsState()
    val isLoading by viewModel.isLoading.collectAsState()
    val charactersError by viewModel.charactersError.collectAsState()
    val charactersErrorSessionExpired by viewModel.charactersErrorSessionExpired.collectAsState()
    val unlocks by viewModel.unlocks.collectAsState()

    // All 21 characters in archive order, locked ones included:
    // locked cards are greyed out with a lock mark + unlock copy, and
    // still open the full detail page (the write entry there is shut).
    val sorted = sortCharactersForDating(characters)

    Scaffold(
        topBar = { TopAppBar(title = { Text(text = stringResource(R.string.characters_title)) }) }
    ) { padding ->
        LazyColumn(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
                .padding(horizontal = PenpalSpacing.page),
            verticalArrangement = Arrangement.spacedBy(PenpalSpacing.item)
        ) {
            item { Spacer(modifier = Modifier.height(4.dp)) }
            item {
                Text(
                    text = stringResource(R.string.characters_intro),
                    style = MaterialTheme.typography.bodyLarge,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }
            // Not registered yet: browse-only status, never an age error.
            if (accountEmail == null) {
                item {
                    Text(
                        text = stringResource(R.string.account_not_logged_in),
                        style = MaterialTheme.typography.bodyMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                }
            }
            // A failed load keeps its error on screen with a retry
            // action; cached characters below stay visible, and an
            // empty list shows the error instead of "no pen pals".
            // The error text itself says what failed (no connection
            // vs server vs session) — it is never a blanket network
            // message.
            val error = charactersError
            if (error != null) {
                item {
                    PaperCard(
                        containerColor = MaterialTheme.colorScheme.surface
                    ) {
                        Column(modifier = Modifier.padding(PenpalSpacing.card)) {
                            Text(
                                text = stringResource(error.resId, *error.args.toTypedArray()),
                                style = MaterialTheme.typography.bodyLarge
                            )
                            if (sorted.isNotEmpty()) {
                                Spacer(modifier = Modifier.height(4.dp))
                                Text(
                                    text = stringResource(R.string.characters_cached_notice),
                                    style = MaterialTheme.typography.bodyMedium,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant
                                )
                            }
                            Spacer(modifier = Modifier.height(12.dp))
                            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                Button(onClick = { viewModel.refresh() }) {
                                    Text(text = stringResource(R.string.action_retry))
                                }
                                if (charactersErrorSessionExpired) {
                                    OutlinedButton(onClick = onLoginClick) {
                                        Text(text = stringResource(R.string.account_login_register))
                                    }
                                }
                            }
                        }
                    }
                }
            }
            if (sorted.isEmpty() && !isLoading && error == null) {
                item {
                    EmptyBox(
                        message = stringResource(R.string.characters_empty),
                        modifier = Modifier.height(120.dp)
                    )
                }
            }
            items(sorted, key = { it.id }) { character ->
                CharacterCard(
                    character = character,
                    onClick = { onCharacterClick(character.id) },
                    unlockHint = if (character.unlocked) {
                        null
                    } else {
                        unlockHintFor(character.id, unlocks)
                    }
                )
            }
            item { Spacer(modifier = Modifier.height(16.dp)) }
        }
    }
}

/**
 * Backend returns gender as "male"/"female" (the task brief said "男"/"女";
 * accept both). Displayed as 男 / 女 in Chinese, Male / Female in English,
 * never as the English code. Unknown values pass through unchanged.
 */
fun displayGender(gender: String?): String? = when (gender?.trim()?.lowercase()) {
    "male", "男" -> if (Locale.getDefault().language == Locale.ENGLISH.language) "Male" else "男"
    "female", "女" -> if (Locale.getDefault().language == Locale.ENGLISH.language) "Female" else "女"
    // Ari (the AI persona) has gender "none": show nothing, never "none".
    "none", "ai", "无", "" -> null
    else -> gender?.takeIf { it.isNotBlank() }
}

/** Ari (AI01), the explicitly-AI confidant, vs the fictional humans. */
val CharacterDto.isAiPersonaCharacter: Boolean
    get() = isAiPersona == true

/** Blue-grey that sets Ari's card apart from the fictional-human cards. */
val AiPersonaBlueGrey = androidx.compose.ui.graphics.Color(0xFF607D9B)

/** "AI 知己" badge shown on Ari's card and detail page. */
@Composable
fun AiPersonaBadge(modifier: Modifier = Modifier) {
    Text(
        text = stringResource(R.string.character_ai_persona_badge),
        style = MaterialTheme.typography.labelSmall,
        color = AiPersonaBlueGrey,
        modifier = modifier
            .clip(RoundedCornerShape(50))
            .background(AiPersonaBlueGrey.copy(alpha = 0.14f))
            .border(
                BorderStroke(1.dp, AiPersonaBlueGrey),
                RoundedCornerShape(50)
            )
            .padding(horizontal = 8.dp, vertical = 2.dp)
    )
}

/**
 * The backend returns photo paths RELATIVE to the server root
 * ("/static/photos/US01/avatar.jpg"). Resolve them against the app's
 * fixed base URL for Coil; absolute HTTPS URLs pass through unchanged.
 * Null / blank / unrecognised values stay null — the caller then
 * shows the initial-letter placeholder, never a broken image.
 *
 * Audit low-risk: only https:// is passed through. An http:// URL
 * returns null (placeholder) — photos must never be fetched over
 * plaintext, even if the backend ever returns one.
 */
fun resolvePhotoUrl(url: String?): String? {
    val u = url?.trim().orEmpty()
    if (u.isBlank()) return null
    if (u.startsWith("https://")) return u
    if (u.startsWith("/")) return ApiClient.DEFAULT_BASE_URL + u
    return null
}

/**
 * The life-photo slots for a character (3 for the fictional humans,
 * 1 abstract-avatar slot for Ari). Real photos (is_placeholder
 * false, photo_url set) are shown as images; slots without a real URL
 * stay labelled placeholders — never presented as a real photo.
 */
fun CharacterDto.photoSlots(): List<CharacterPhotoDto> {
    val all = photos ?: emptyList()
    // Ari has one abstract avatar slot, not 3 life photos; likewise a
    // payload with a single photo renders as one image — never pad
    // with empty carousel slots / indicators.
    if (isAiPersonaCharacter || all.size == 1) {
        return all.take(1).ifEmpty {
            listOf(CharacterPhotoDto(photoUrl = null, isPlaceholder = true, label = null))
        }
    }
    val real = all.take(3)
    return real + List(3 - real.size) {
        // Label is null: the UI falls back to stringResource(character_ai_label),
        // so the placeholder text follows the app language.
        CharacterPhotoDto(
            photoUrl = null,
            isPlaceholder = true,
            label = null
        )
    }
}

/** Avatar: the real photo when available, else the initial-letter placeholder. */
@Composable
fun CharacterAvatar(character: CharacterDto, size: androidx.compose.ui.unit.Dp) {
    val url = resolvePhotoUrl(character.photoUrl)
    var loadFailed by remember(url) { mutableStateOf(false) }
    // Postage-stamp portrait: nearly square, hairline border, like a
    // photo pasted onto a postcard.
    if (url == null || loadFailed) {
        Box(
            modifier = Modifier
                .size(size)
                .clip(RoundedCornerShape(3.dp))
                .background(MaterialTheme.colorScheme.primaryContainer)
                .border(
                    BorderStroke(1.dp, MaterialTheme.colorScheme.outlineVariant),
                    RoundedCornerShape(3.dp)
                ),
            contentAlignment = Alignment.Center
        ) {
            Text(
                text = character.name.firstOrNull()?.toString() ?: "？",
                style = MaterialTheme.typography.headlineMedium,
                color = MaterialTheme.colorScheme.onPrimaryContainer
            )
        }
    } else {
        AsyncImage(
            model = ImageRequest.Builder(LocalContext.current)
                .data(url)
                .crossfade(true)
                .build(),
            contentDescription = stringResource(R.string.character_photo_desc, character.name),
            contentScale = ContentScale.Crop,
            modifier = Modifier
                .size(size)
                .clip(RoundedCornerShape(3.dp))
                .border(
                    BorderStroke(1.dp, MaterialTheme.colorScheme.outlineVariant),
                    RoundedCornerShape(3.dp)
                ),
            onError = { loadFailed = true }
        )
    }
}

@Composable
fun CharacterCard(
    character: CharacterDto,
    onClick: () -> Unit,
    /** Null = unlocked (unchanged card); non-null = locked, greyed out
     * with a lock mark + the unlock copy. The card stays clickable:
     * the detail page shows the full profile, only writing is shut. */
    unlockHint: UnlockHint? = null
) {
    val locked = unlockHint != null
    PaperCard(
        modifier = Modifier
            .fillMaxWidth()
            .then(if (locked) Modifier.alpha(0.72f) else Modifier)
            // Ari's card carries a blue-grey border, distinct from the
            // fictional-human cards.
            .then(
                if (character.isAiPersonaCharacter) {
                    Modifier.border(
                        BorderStroke(1.5.dp, AiPersonaBlueGrey),
                        MaterialTheme.shapes.medium
                    )
                } else {
                    Modifier
                }
            )
            .clickable(onClick = onClick),
        containerColor = MaterialTheme.colorScheme.surfaceVariant
    ) {
        Row(
            modifier = Modifier.padding(PenpalSpacing.card),
            horizontalArrangement = Arrangement.spacedBy(16.dp),
            verticalAlignment = Alignment.CenterVertically
        ) {
            Column(horizontalAlignment = Alignment.CenterHorizontally) {
                CharacterAvatar(character = character, size = 64.dp)
                Spacer(modifier = Modifier.height(4.dp))
                PostmarkLabel(
                    text = stringResource(
                        if (character.isAiPersonaCharacter) {
                            R.string.character_ai_persona_label
                        } else {
                            R.string.character_ai_label
                        }
                    )
                )
            }
            Column(modifier = Modifier.weight(1f)) {
                Row(
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Text(
                        text = character.name,
                        style = MaterialTheme.typography.titleMedium,
                        color = if (locked) {
                            MaterialTheme.colorScheme.onSurfaceVariant
                        } else {
                            MaterialTheme.colorScheme.onSurface
                        }
                    )
                    if (character.isAiPersonaCharacter) {
                        AiPersonaBadge()
                    }
                }
                Spacer(modifier = Modifier.height(4.dp))
                Text(
                    text = listOfNotNull(
                        displayGender(character.gender),
                        character.age?.let { stringResource(R.string.character_age, it) },
                        character.occupation
                    ).joinToString(" · "),
                    style = MaterialTheme.typography.bodyMedium
                )
                if (!character.hobbies.isNullOrEmpty()) {
                    Spacer(modifier = Modifier.height(4.dp))
                    Text(
                        text = stringResource(
                            R.string.character_hobbies,
                            character.hobbies!!.joinToString("、")
                        ),
                        style = MaterialTheme.typography.bodyMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                        maxLines = 2
                    )
                }
                character.motto?.takeIf { it.isNotBlank() }?.let { motto ->
                    Spacer(modifier = Modifier.height(4.dp))
                    Text(
                        text = "“$motto”",
                        style = MaterialTheme.typography.bodyMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                        maxLines = 2
                    )
                }
                if (locked) {
                    Spacer(modifier = Modifier.height(8.dp))
                    Row(
                        horizontalArrangement = Arrangement.spacedBy(4.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Icon(
                            Icons.Filled.Lock,
                            contentDescription = stringResource(R.string.character_locked),
                            modifier = Modifier.size(16.dp),
                            tint = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                        Text(
                            text = stringResource(R.string.character_locked),
                            style = MaterialTheme.typography.bodyMedium,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }
                    Spacer(modifier = Modifier.height(4.dp))
                    unlockHint?.let { hint ->
                        Text(
                            text = unlockHintText(hint),
                            style = MaterialTheme.typography.bodyMedium,
                            color = MaterialTheme.colorScheme.primary
                        )
                    }
                }
            }
        }
    }
}

// ---------- Character detail + thread ----------

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun CharacterDetailScreen(
    characterId: String,
    viewModel: CharactersViewModel,
    onWriteClick: () -> Unit,
    onLetterClick: (Int) -> Unit,
    onBack: () -> Unit,
    /** False = anonymous browsing: the write entry is visibly disabled
     * with a prompt + a register action (writing needs an email account). */
    isRegistered: Boolean = true,
    onRegisterClick: () -> Unit = {}
) {
    var character by remember { mutableStateOf<CharacterDto?>(null) }
    val thread by viewModel.thread(characterId).collectAsState(initial = emptyList())
    val notice by viewModel.notice.collectAsState()
    val unlocks by viewModel.unlocks.collectAsState()

    val snackbarHostState = remember { SnackbarHostState() }
    val noticeText = notice?.let { stringResource(it.resId, *it.args.toTypedArray()) }
    LaunchedEffect(noticeText) {
        noticeText?.let {
            snackbarHostState.showSnackbar(it)
            viewModel.clearNotice()
        }
    }

    LaunchedEffect(characterId) {
        character = viewModel.loadCharacter(characterId)
    }

    Scaffold(
        snackbarHost = { SnackbarHost(snackbarHostState) },
        topBar = {
            TopAppBar(
                title = { Text(text = character?.name ?: stringResource(R.string.characters_title)) },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(
                            Icons.AutoMirrored.Filled.ArrowBack,
                            contentDescription = stringResource(R.string.action_back)
                        )
                    }
                }
            )
        }
    ) { padding ->
        val current = character
        if (current == null) {
            Column(
                modifier = Modifier
                    .fillMaxSize()
                    .padding(padding),
                verticalArrangement = Arrangement.Center,
                horizontalAlignment = Alignment.CenterHorizontally
            ) {
                CircularProgressIndicator()
            }
            return@Scaffold
        }
        LazyColumn(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
                .padding(horizontal = PenpalSpacing.page),
            verticalArrangement = Arrangement.spacedBy(PenpalSpacing.item)
        ) {
            item { Spacer(modifier = Modifier.height(4.dp)) }
            item {
                PaperCard(
                    containerColor = MaterialTheme.colorScheme.surface
                ) {
                    Column(modifier = Modifier.padding(PenpalSpacing.card)) {
                        Row(
                            horizontalArrangement = Arrangement.spacedBy(16.dp),
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            Column(horizontalAlignment = Alignment.CenterHorizontally) {
                                CharacterAvatar(character = current, size = 96.dp)
                                Spacer(modifier = Modifier.height(4.dp))
                                PostmarkLabel(
                                    text = stringResource(
                                        if (current.isAiPersonaCharacter) {
                                            R.string.character_ai_persona_label
                                        } else {
                                            R.string.character_ai_label
                                        }
                                    )
                                )
                            }
                            Column(modifier = Modifier.weight(1f)) {
                                Row(
                                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                                    verticalAlignment = Alignment.CenterVertically
                                ) {
                                    Text(
                                        text = current.name,
                                        style = MaterialTheme.typography.titleLarge
                                    )
                                    if (current.isAiPersonaCharacter) {
                                        AiPersonaBadge()
                                    }
                                }
                                Spacer(modifier = Modifier.height(4.dp))
                                Text(
                                    text = listOfNotNull(
                                        displayGender(current.gender),
                                        current.age?.let { stringResource(R.string.character_age, it) },
                                        current.occupation,
                                        current.city
                                    ).joinToString(" · "),
                                    style = MaterialTheme.typography.bodyMedium
                                )
                                Spacer(modifier = Modifier.height(4.dp))
                                Text(
                                    text = "${stringResource(R.string.character_relationship)} · " +
                                        stringResource(
                                            if (current.isAiPersonaCharacter) {
                                                R.string.character_ai_persona_label
                                            } else {
                                                R.string.character_ai_label
                                            }
                                        ),
                                    style = MaterialTheme.typography.bodyMedium,
                                    color = MaterialTheme.colorScheme.primary
                                )
                            }
                        }
                        current.motto?.takeIf { it.isNotBlank() }?.let { motto ->
                            Spacer(modifier = Modifier.height(12.dp))
                            Text(
                                text = stringResource(R.string.character_motto_title),
                                style = MaterialTheme.typography.titleMedium
                            )
                            Spacer(modifier = Modifier.height(4.dp))
                            Text(
                                text = "“$motto”",
                                style = MaterialTheme.typography.bodyLarge
                            )
                        }
                        current.appearance?.let {
                            Spacer(modifier = Modifier.height(8.dp))
                            Text(text = it, style = MaterialTheme.typography.bodyLarge)
                        }
                        current.personality?.let {
                            Spacer(modifier = Modifier.height(8.dp))
                            Text(text = it, style = MaterialTheme.typography.bodyLarge)
                        }
                        if (!current.hobbies.isNullOrEmpty()) {
                            Spacer(modifier = Modifier.height(12.dp))
                            Text(
                                text = stringResource(R.string.character_hobbies_title),
                                style = MaterialTheme.typography.titleMedium
                            )
                            Spacer(modifier = Modifier.height(4.dp))
                            Text(
                                text = current.hobbies!!.joinToString("、"),
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                        }
                        if (!current.topics.isNullOrEmpty()) {
                            Spacer(modifier = Modifier.height(12.dp))
                            Text(
                                text = stringResource(R.string.character_topics),
                                style = MaterialTheme.typography.titleMedium
                            )
                            Spacer(modifier = Modifier.height(4.dp))
                            Text(
                                text = current.topics!!.joinToString("、"),
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                        }
                    }
                }
            }
            // ---- 3 life photos (real image when the backend has one, else placeholder) ----
            item {
                PaperSectionTitle(text = stringResource(R.string.character_life_photos))
            }
            items(current.photoSlots()) { photo ->
                val photoUrl = resolvePhotoUrl(photo.photoUrl)
                var photoFailed by remember(photoUrl) { mutableStateOf(false) }
                val showReal = photoUrl != null && photo.isPlaceholder != true && !photoFailed
                PaperCard(
                    containerColor = MaterialTheme.colorScheme.surfaceVariant
                ) {
                    Column(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(PenpalSpacing.card),
                        horizontalAlignment = Alignment.CenterHorizontally
                    ) {
                        if (showReal) {
                            AsyncImage(
                                model = ImageRequest.Builder(LocalContext.current)
                                    .data(photoUrl)
                                    .crossfade(true)
                                    .build(),
                                contentDescription = photo.scene
                                    ?: stringResource(R.string.character_photo_fallback),
                                contentScale = ContentScale.Crop,
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .aspectRatio(3f / 4f)
                                    .clip(RoundedCornerShape(3.dp)),
                                onError = { photoFailed = true }
                            )
                            Spacer(modifier = Modifier.height(8.dp))
                        }
                        Text(
                            text = photo.scene ?: stringResource(R.string.character_photo_fallback),
                            style = MaterialTheme.typography.bodyLarge
                        )
                        Spacer(modifier = Modifier.height(4.dp))
                        Text(
                            text = photo.label ?: stringResource(R.string.character_ai_label),
                            style = MaterialTheme.typography.bodyMedium,
                            color = MaterialTheme.colorScheme.primary
                        )
                        if (!showReal) {
                            Spacer(modifier = Modifier.height(4.dp))
                            Text(
                                text = stringResource(R.string.character_photo_not_live),
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                                textAlign = TextAlign.Center
                            )
                        }
                    }
                }
            }
            item {
                // Write gate, mirroring canWriteToCharacter's rule:
                // locked OR unregistered keeps the entry shut; the two
                // shut states say why (unlock copy vs register prompt).
                if (!current.unlocked) {
                    // Locked character: the full profile + photos above
                    // stay visible, only the write entry is shut, with
                    // the unlock copy underneath — never a dead button
                    // with no reason, and never a way through to the
                    // write screen (the server 403s locked writes too).
                    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                        Button(
                            onClick = {},
                            enabled = false,
                            modifier = Modifier.fillMaxWidth().height(48.dp)
                        ) {
                            Text(text = stringResource(R.string.character_write))
                        }
                        Text(
                            text = unlockHintText(unlockHintFor(current.id, unlocks)),
                            style = MaterialTheme.typography.bodyMedium,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }
                } else if (isRegistered) {
                    Button(
                        onClick = onWriteClick,
                        modifier = Modifier.fillMaxWidth().height(48.dp)
                    ) {
                        Text(text = stringResource(R.string.character_write))
                    }
                } else {
                    // Anonymous browsing: the entry is visibly disabled
                    // and says why, with a direct route to register —
                    // never let the user write a whole letter first and
                    // only then discover they cannot send it.
                    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                        Button(
                            onClick = {},
                            enabled = false,
                            modifier = Modifier.fillMaxWidth().height(48.dp)
                        ) {
                            Text(text = stringResource(R.string.character_write))
                        }
                        Text(
                            text = stringResource(R.string.err_email_required),
                            style = MaterialTheme.typography.bodyMedium,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                        OutlinedButton(
                            onClick = onRegisterClick,
                            modifier = Modifier.fillMaxWidth().height(48.dp)
                        ) {
                            Text(text = stringResource(R.string.account_login_register))
                        }
                    }
                }
            }
            item {
                PaperSectionTitle(
                    text = stringResource(R.string.character_thread_count, thread.size)
                )
            }
            if (thread.isEmpty()) {
                item {
                    EmptyBox(
                        message = stringResource(R.string.letter_thread_empty),
                        modifier = Modifier.height(80.dp)
                    )
                }
            }
            items(thread, key = { it.id }) { letter ->
                LetterRow(letter = letter, onClick = { onLetterClick(letter.id) })
            }
            item { Spacer(modifier = Modifier.height(16.dp)) }
        }
    }
}

@Composable
fun LetterRow(letter: LetterDto, onClick: () -> Unit) {
    PaperCard(
        modifier = Modifier
            .fillMaxWidth()
            .clickable(onClick = onClick),
        containerColor = if (letter.direction == "ai") {
                MaterialTheme.colorScheme.surface
            } else {
                MaterialTheme.colorScheme.surfaceVariant
            }
    ) {
        Column(modifier = Modifier.padding(PenpalSpacing.card)) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween
            ) {
                Text(
                    text = if (letter.direction == "ai") {
                        stringResource(R.string.letter_from_friend)
                    } else {
                        stringResource(R.string.letter_from_me)
                    },
                    style = MaterialTheme.typography.labelLarge,
                    color = MaterialTheme.colorScheme.primary
                )
                if (letter.direction == "ai" && letter.aiGenerated == true) {
                    PostmarkLabel(text = stringResource(R.string.letter_ai_label))
                }
            }
            Spacer(modifier = Modifier.height(4.dp))
            Text(
                text = letter.text.take(120) + if (letter.text.length > 120) "…" else "",
                style = MaterialTheme.typography.bodyLarge
            )
            Spacer(modifier = Modifier.height(8.dp))
            letter.deliveryStageText?.takeIf { it.isNotBlank() }?.let { stage ->
                Text(
                    text = stage,
                    style = MaterialTheme.typography.bodyMedium,
                    color = MaterialTheme.colorScheme.primary
                )
                Spacer(modifier = Modifier.height(4.dp))
            }
            Text(
                text = listOfNotNull(
                    stringResource(
                        R.string.home_sent_time,
                        formatDateTimeShanghai(letter.createdAt)
                    ).takeIf { !letter.createdAt.isNullOrBlank() },
                    letterReadLine(letter),
                    expectedReplyText(letter.expectedReplyAt, letter.replyDueAt)
                        .takeIf { it.isNotBlank() && letter.direction == "user" }
                ).joinToString(" · "),
                style = MaterialTheme.typography.bodyMedium,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )
        }
    }
}

// ---------- Write a letter ----------

class WriteLetterViewModel(
    private val repository: PenpalRepository,
    private val settings: SettingsStore
) : ViewModel() {

    private val _isSending = MutableStateFlow(false)
    val isSending: StateFlow<Boolean> = _isSending

    private val _notice = MutableStateFlow<Notice?>(null)
    val notice: StateFlow<Notice?> = _notice

    /** The letter just sent (null until a send succeeds). The write
     * screen auto-returns to the timeline on this signal — the new
     * letter is already in Room (sendLetter inserts it), so the
     * timeline shows it with its backend-computed expected reply time. */
    private val _sentLetter = MutableStateFlow<LetterDto?>(null)
    val sentLetter: StateFlow<LetterDto?> = _sentLetter

    /** Crisis hotlines to show immediately (send success OR rejection). */
    private val _crisisResources = MutableStateFlow<List<CrisisResourceDto>?>(null)
    val crisisResources: StateFlow<List<CrisisResourceDto>?> = _crisisResources

    fun clearCrisisResources() {
        _crisisResources.value = null
    }

    fun send(characterId: String, text: String) {
        viewModelScope.launch {
            // Defence in depth for the write gate: anonymous accounts
            // never reach the API (the UI disables the entry, and the
            // server 403s too) — show the localised prompt instead.
            if (settings.accountEmail.first() == null) {
                _notice.value = Notice(R.string.err_email_required)
                return@launch
            }
            _isSending.value = true
            repository.sendLetter(characterId, text.trim())
                .onSuccess {
                    _sentLetter.value = it
                    if (!it.crisisResources.isNullOrEmpty()) {
                        _crisisResources.value = it.crisisResources
                    }
                }
                .onFailure {
                    val (notice, resources) = it.noticeAndCrisisResources()
                    _notice.value = notice
                    if (!resources.isNullOrEmpty()) {
                        _crisisResources.value = resources
                    }
                    // A failed send can mean the server already holds a
                    // letter we have not cached (e.g. the 409
                    // unanswered-letter case): pull the timeline so Home
                    // shows it with its delivery status + expected reply
                    // time instead of "还没有信".
                    runCatching { repository.refreshLetters() }
                }
            _isSending.value = false
        }
    }

    fun clearNotice() {
        _notice.value = null
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun WriteLetterScreen(
    characterId: String,
    viewModel: WriteLetterViewModel,
    onSent: () -> Unit,
    onBack: () -> Unit,
    /** False = anonymous browsing: show the gate, not the editor. */
    isRegistered: Boolean = true,
    onRegisterClick: () -> Unit = {}
) {
    var text by remember { mutableStateOf("") }
    val isSending by viewModel.isSending.collectAsState()
    val notice by viewModel.notice.collectAsState()
    val sentLetter by viewModel.sentLetter.collectAsState()
    val crisisResources by viewModel.crisisResources.collectAsState()

    // Crisis hotlines: shown immediately on send success or rejection,
    // over whichever screen state is underneath.
    crisisResources?.takeIf { it.isNotEmpty() }?.let { resources ->
        AlertDialog(
            onDismissRequest = { viewModel.clearCrisisResources() },
            title = { Text(text = stringResource(R.string.crisis_dialog_title)) },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text(text = stringResource(R.string.crisis_dialog_body))
                    resources.forEach { r ->
                        Text(
                            text = listOfNotNull(
                                "${r.name}：${r.number}",
                                r.note?.takeIf { it.isNotBlank() }
                                    ?.let { "（$it）" }
                            ).joinToString(""),
                            fontWeight = FontWeight.Bold
                        )
                    }
                }
            },
            confirmButton = {
                TextButton(onClick = { viewModel.clearCrisisResources() }) {
                    Text(text = stringResource(R.string.crisis_dialog_ok))
                }
            }
        )
    }

    // Send success returns straight to the timeline: the old
    // confirmation screen stranded users here (they read the standstill
    // as "not sent"). The effect key only changes null -> letter, so
    // recomposition or returning from background cannot fire onSent
    // twice; the write screen's ViewModel dies with its back-stack
    // entry, so a later visit starts from null again.
    LaunchedEffect(sentLetter) {
        if (sentLetter != null) onSent()
    }

    val snackbarHostState = remember { SnackbarHostState() }
    val noticeText = notice?.let { stringResource(it.resId, *it.args.toTypedArray()) }
    LaunchedEffect(noticeText) {
        noticeText?.let {
            snackbarHostState.showSnackbar(it)
            viewModel.clearNotice()
        }
    }

    Scaffold(
        snackbarHost = { SnackbarHost(snackbarHostState) },
        topBar = {
            TopAppBar(
                title = { Text(text = stringResource(R.string.letter_write_title)) },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(
                            Icons.AutoMirrored.Filled.ArrowBack,
                            contentDescription = stringResource(R.string.action_back)
                        )
                    }
                }
            )
        }
    ) { padding ->
        if (!isRegistered) {
            // ---- Anonymous gate: no editor at all, just the prompt and
            // a direct route to register. ----
            Column(
                modifier = Modifier
                    .fillMaxSize()
                    .padding(padding)
                    .padding(PenpalSpacing.card),
                verticalArrangement = Arrangement.spacedBy(12.dp)
            ) {
                Text(
                    text = stringResource(R.string.err_email_required),
                    style = MaterialTheme.typography.headlineMedium
                )
                Text(
                    text = stringResource(R.string.account_not_logged_in),
                    style = MaterialTheme.typography.bodyLarge,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
                Button(
                    onClick = onRegisterClick,
                    modifier = Modifier.fillMaxWidth().height(48.dp)
                ) {
                    Text(text = stringResource(R.string.account_login_register))
                }
            }
            return@Scaffold
        }
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
                .padding(horizontal = PenpalSpacing.page, vertical = PenpalSpacing.item),
            verticalArrangement = Arrangement.spacedBy(PenpalSpacing.item)
        ) {
            Text(
                text = stringResource(R.string.letter_write_intro),
                style = MaterialTheme.typography.bodyLarge,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )
            // Manuscript paper: fresh-sheet surface, hairline border,
            // serif letter type with roomy leading — writing and
            // reading share one sheet (see LetterBodyStyle).
            OutlinedTextField(
                value = text,
                onValueChange = { if (it.length <= MAX_LETTER_CHARS) text = it },
                label = { Text(text = stringResource(R.string.letter_hint)) },
                textStyle = LetterBodyStyle,
                shape = MaterialTheme.shapes.medium,
                colors = OutlinedTextFieldDefaults.colors(
                    focusedContainerColor = MaterialTheme.colorScheme.surface,
                    unfocusedContainerColor = MaterialTheme.colorScheme.surface,
                    focusedBorderColor = MaterialTheme.colorScheme.primary,
                    unfocusedBorderColor = MaterialTheme.colorScheme.outlineVariant
                ),
                modifier = Modifier
                    .fillMaxWidth()
                    .weight(1f),
                minLines = 10
            )
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Text(
                    text = stringResource(R.string.letter_chars, text.length),
                    style = MaterialTheme.typography.bodyMedium,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }
            Button(
                onClick = { viewModel.send(characterId, text) },
                enabled = text.isNotBlank() && !isSending,
                modifier = Modifier.fillMaxWidth().height(48.dp)
            ) {
                if (isSending) {
                    CircularProgressIndicator(
                        modifier = Modifier.padding(end = 8.dp),
                        strokeWidth = 2.dp
                    )
                    Text(text = stringResource(R.string.letter_sending))
                } else {
                    Text(text = stringResource(R.string.letter_send))
                }
            }
        }
    }
}

// ---------- Letter detail ----------

class LetterDetailViewModel(
    private val repository: PenpalRepository,
    settings: SettingsStore? = null
) : ViewModel() {

    /** Characters (name/city for the letter-paper header + postmark). */
    val characters: StateFlow<List<CharacterDto>> = repository.characters
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), emptyList())

    /** Virtual-world name for the signature of my own letters. */
    val displayName: StateFlow<String?> = (settings?.displayName
        ?: kotlinx.coroutines.flow.flowOf(null))
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), null)

    private val _letter = MutableStateFlow<LetterDto?>(null)
    val letter: StateFlow<LetterDto?> = _letter

    private val _notice = MutableStateFlow<Notice?>(null)
    val notice: StateFlow<Notice?> = _notice

    fun load(letterId: Int) {
        viewModelScope.launch {
            _letter.value = repository.getLetter(letterId)
            repository.refreshLetters()
            _letter.value = repository.getLetter(letterId)
        }
    }

    /** Only AI replies can be marked read (server rule); awards +1 point.
     * [onMarked] runs after a successful mark so the caller can refresh
     * the unread badge / timeline. */
    fun markRead(onMarked: (() -> Unit)? = null) {
        val current = _letter.value ?: return
        if (current.direction != "ai") return
        if ((current.userReadAt ?: current.readAt) != null) return
        viewModelScope.launch {
            repository.markLetterRead(current.id)
                .onSuccess {
                    _letter.value = repository.getLetter(current.id)
                    repository.refreshLetters()
                    onMarked?.invoke()
                }
                .onFailure { _notice.value = it.userNotice() }
        }
    }

    fun clearNotice() {
        _notice.value = null
    }

    /** The thread for one character (oldest first), for the reply gate:
     * the server allows the next letter only when no user letter for
     * this character is still in_transit (409 unanswered_letter). */
    fun thread(characterId: String) = repository.lettersForCharacter(characterId)
}

/**
 * Whether the "Reply" button on an AI letter's detail page may open the
 * write screen. Mirrors the server's turn-taking rule exactly: one
 * outstanding (in_transit) user letter per character blocks the next
 * send (409 unanswered_letter). A reply still in transit is not
 * reply-able either — it has not been delivered yet.
 */
fun canReplyToLetter(letter: LetterDto, thread: List<LetterDto>): Boolean {
    if (letter.direction != "ai") return false
    if (letter.status == "in_transit") return false
    return thread
        .filter { it.characterId == letter.characterId }
        .none { it.direction == "user" && it.status == "in_transit" }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun LetterDetailScreen(
    viewModel: LetterDetailViewModel,
    onBack: () -> Unit,
    onMarkedRead: () -> Unit = {},
    /** Opens the write screen for this letter's character. */
    onReplyClick: (String) -> Unit = {},
    /** False = anonymous browsing: the reply entry is visibly disabled
     * with a prompt + a register action (writing needs an email account). */
    isRegistered: Boolean = true,
    onRegisterClick: () -> Unit = {}
) {
    val letter by viewModel.letter.collectAsState()
    val characters by viewModel.characters.collectAsState()
    val displayName by viewModel.displayName.collectAsState()
    val notice by viewModel.notice.collectAsState()
    var rulesExpanded by remember { mutableStateOf(false) }

    // The character's thread, for the reply gate below. The flow only
    // emits the cached thread once the letter itself is loaded, so the
    // reply button waits until the thread actually contains this letter
    // (threadLoaded) instead of deciding on an empty initial list.
    val thread by viewModel.thread(letter?.characterId ?: "").collectAsState(initial = emptyList())
    val threadLoaded = letter?.let { shown -> thread.any { it.id == shown.id } } ?: false

    val snackbarHostState = remember { SnackbarHostState() }
    val noticeText = notice?.let { stringResource(it.resId, *it.args.toTypedArray()) }
    LaunchedEffect(noticeText) {
        noticeText?.let {
            snackbarHostState.showSnackbar(it)
            viewModel.clearNotice()
        }
    }

    // Opening a reply marks it read (POST /letters/{id}/read) and refreshes
    // the timeline + unread badge. The guard in markRead keeps this
    // idempotent — already-read letters are never re-marked.
    val currentLetter = letter
    LaunchedEffect(currentLetter?.id, currentLetter?.direction) {
        val current = currentLetter ?: return@LaunchedEffect
        if (current.direction == "ai" && (current.userReadAt ?: current.readAt) == null) {
            viewModel.markRead { onMarkedRead() }
        }
    }

    Scaffold(
        snackbarHost = { SnackbarHost(snackbarHostState) },
        topBar = {
            TopAppBar(
                title = {
                    Text(
                        text = if (letter?.direction == "ai") {
                            stringResource(R.string.letter_from_friend)
                        } else {
                            stringResource(R.string.letter_from_me)
                        }
                    )
                },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(
                            Icons.AutoMirrored.Filled.ArrowBack,
                            contentDescription = stringResource(R.string.action_back)
                        )
                    }
                }
            )
        }
    ) { padding ->
        val current = letter
        if (current == null) {
            Column(
                modifier = Modifier
                    .fillMaxSize()
                    .padding(padding),
                verticalArrangement = Arrangement.Center,
                horizontalAlignment = Alignment.CenterHorizontally
            ) {
                CircularProgressIndicator()
            }
            return@Scaffold
        }
        val character = characters.firstOrNull { it.id == current.characterId }
        val characterName = character?.name ?: stringResource(R.string.home_friend_fallback)
        val city = character?.city?.takeIf { it.isNotBlank() }.orEmpty()
        val received = current.direction == "ai"
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
                .padding(horizontal = PenpalSpacing.page, vertical = PenpalSpacing.item)
                .verticalScroll(rememberScrollState()),
            verticalArrangement = Arrangement.spacedBy(PenpalSpacing.item)
        ) {
            // ---- One sheet of ruled letter paper ----
            PaperCard(containerColor = MaterialTheme.colorScheme.surface) {
                RuledPaper {
                    Column(modifier = Modifier.padding(PenpalSpacing.card)) {
                        // Header: place + date on the left, the same
                        // sending postmark as on the envelope (small)
                        // and the AI label on the right. The AI label
                        // is a compliance surface: kept, not weakened.
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.Top
                        ) {
                            Column(modifier = Modifier.weight(1f)) {
                                Text(
                                    text = if (received) {
                                        stringResource(
                                            R.string.letter_from_place,
                                            listOf(characterName, city)
                                                .filter { it.isNotBlank() }
                                                .joinToString(" · ")
                                        )
                                    } else {
                                        stringResource(
                                            R.string.letter_to_place,
                                            listOf(characterName, city)
                                                .filter { it.isNotBlank() }
                                                .joinToString(" · ")
                                        )
                                    },
                                    style = MaterialTheme.typography.bodyMedium,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant
                                )
                                Text(
                                    text = formatDateTimeShanghai(current.createdAt),
                                    style = MaterialTheme.typography.bodyMedium,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant
                                )
                                if (received) {
                                    Spacer(modifier = Modifier.height(6.dp))
                                    PostmarkLabel(
                                        text = stringResource(R.string.letter_ai_label)
                                    )
                                }
                            }
                            Postmark(
                                place = if (received) city else currentUserRegionLabel(),
                                dateRaw = current.createdAt,
                                bottom = if (received) {
                                    countryCodeForCharacterId(current.characterId)
                                } else {
                                    ""
                                },
                                color = MaterialTheme.colorScheme.primary,
                                tilt = postmarkTilt(current.id),
                                diameter = 58.dp
                            )
                        }
                        Spacer(modifier = Modifier.height(PenpalSpacing.tight))
                        PaperRule()
                        Spacer(modifier = Modifier.height(PenpalSpacing.item))
                        // Body: unified readable serif for everyone;
                        // per-character voice lives in the signature
                        // (placeholder handwriting until P1 fonts).
                        current.text.split("\n").map { it.trim() }
                            .filter { it.isNotEmpty() }
                            .forEachIndexed { index, paragraph ->
                                if (index > 0) {
                                    Spacer(modifier = Modifier.height(PenpalSpacing.tight))
                                }
                                Text(
                                    text = paragraph,
                                    style = LetterBodyStyle,
                                    color = MaterialTheme.colorScheme.onSurface
                                )
                            }
                        // Enclosed-photo slot (P0 placeholder): where a
                        // photo sent with a future reply will sit, as a
                        // white-bordered print tucked into the letter.
                        if (received) {
                            Spacer(modifier = Modifier.height(PenpalSpacing.item))
                            Box(
                                modifier = Modifier
                                    .fillMaxWidth(0.72f)
                                    .align(Alignment.CenterHorizontally)
                                    .rotate(-1f)
                                    .background(PhotoPaperWhite)
                                    .border(1.dp, MaterialTheme.colorScheme.outlineVariant)
                                    .padding(10.dp)
                            ) {
                                Column(horizontalAlignment = Alignment.CenterHorizontally) {
                                    Box(
                                        modifier = Modifier
                                            .fillMaxWidth()
                                            .aspectRatio(4f / 3f)
                                            .background(MaterialTheme.colorScheme.surfaceVariant),
                                        contentAlignment = Alignment.Center
                                    ) {
                                        Text(
                                            text = stringResource(
                                                R.string.letter_photo_placeholder_title
                                            ),
                                            style = SignatureStyle,
                                            color = MaterialTheme.colorScheme.onSurfaceVariant
                                        )
                                    }
                                    Spacer(modifier = Modifier.height(6.dp))
                                    Text(
                                        text = stringResource(
                                            R.string.letter_photo_placeholder_body
                                        ),
                                        style = MaterialTheme.typography.bodySmall,
                                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                                        textAlign = TextAlign.Center
                                    )
                                    Spacer(modifier = Modifier.height(4.dp))
                                    PostmarkLabel(
                                        text = stringResource(R.string.letter_ai_label)
                                    )
                                }
                            }
                        }
                        // Signature block, bottom right.
                        Spacer(modifier = Modifier.height(PenpalSpacing.item))
                        Column(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalAlignment = Alignment.End
                        ) {
                            HorizontalDivider(
                                modifier = Modifier.width(120.dp),
                                color = MaterialTheme.colorScheme.outlineVariant
                            )
                            Spacer(modifier = Modifier.height(4.dp))
                            Text(
                                text = if (received) {
                                    characterName
                                } else {
                                    displayName?.takeIf { it.isNotBlank() }
                                        ?: stringResource(R.string.envelope_me)
                                },
                                style = SignatureStyle,
                                color = MaterialTheme.colorScheme.onSurface
                            )
                            Text(
                                text = formatDateShanghai(current.createdAt),
                                style = MaterialTheme.typography.bodySmall,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                        }
                        // In transit: route + stage + expected arrival
                        // DATE only; the pace rules fold away.
                        if (isInTransit(current)) {
                            Spacer(modifier = Modifier.height(PenpalSpacing.item))
                            PaperRule()
                            Spacer(modifier = Modifier.height(PenpalSpacing.tight))
                            current.deliveryStageText?.takeIf { it.isNotBlank() }?.let { stage ->
                                Text(
                                    text = stage,
                                    style = MaterialTheme.typography.bodyMedium,
                                    color = MaterialTheme.colorScheme.primary
                                )
                                Spacer(modifier = Modifier.height(6.dp))
                            }
                            InTransitRoute(
                                fromLabel = currentUserRegionLabel(),
                                toLabel = city,
                                stage = current.deliveryStage
                            )
                            val arrival = expectedArrivalText(
                                current.expectedReplyAt, current.replyDueAt
                            )
                            if (arrival.isNotBlank()) {
                                Spacer(modifier = Modifier.height(6.dp))
                                Text(
                                    text = arrival,
                                    style = MaterialTheme.typography.bodyMedium,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant
                                )
                            }
                            TextButton(onClick = { rulesExpanded = !rulesExpanded }) {
                                Text(
                                    text = stringResource(
                                        if (rulesExpanded) {
                                            R.string.letter_rules_collapse
                                        } else {
                                            R.string.letter_rules_expand
                                        }
                                    )
                                )
                            }
                            if (rulesExpanded) {
                                Text(
                                    text = stringResource(
                                        if (current.isFirst == true) {
                                            R.string.letter_first_note
                                        } else {
                                            R.string.letter_detail_rule
                                        }
                                    ),
                                    style = MaterialTheme.typography.bodyMedium,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant
                                )
                            }
                        } else {
                            current.deliveryStageText?.takeIf { it.isNotBlank() }?.let { stage ->
                                Spacer(modifier = Modifier.height(12.dp))
                                Text(
                                    text = stage,
                                    style = MaterialTheme.typography.bodyMedium,
                                    color = MaterialTheme.colorScheme.primary
                                )
                            }
                        }
                        if (received && current.status == "in_transit") {
                            Spacer(modifier = Modifier.height(12.dp))
                            Text(
                                text = stringResource(R.string.letter_reply_waiting),
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                        }
                        Spacer(modifier = Modifier.height(12.dp))
                        Text(
                            text = letterReadLine(current),
                            style = MaterialTheme.typography.bodyMedium,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }
                }
            }
            if (received) {
                val alreadyRead = (current.userReadAt ?: current.readAt) != null
                Button(
                    onClick = { viewModel.markRead { onMarkedRead() } },
                    enabled = !alreadyRead,
                    modifier = Modifier.fillMaxWidth().height(48.dp)
                ) {
                    Text(
                        text = if (!alreadyRead) {
                            stringResource(R.string.letter_mark_read)
                        } else {
                            stringResource(R.string.letter_read)
                        }
                    )
                }
                // ---- Reply: opens the write screen for this character.
                // Only once the thread is loaded (never decide on the
                // empty initial list), and only when the turn-taking
                // rule allows a new letter — otherwise the button stays
                // disabled with the reason, never a tap-then-error.
                if (threadLoaded) {
                    if (!isRegistered) {
                        Button(
                            onClick = {},
                            enabled = false,
                            modifier = Modifier.fillMaxWidth().height(48.dp)
                        ) {
                            Text(text = stringResource(R.string.letter_reply))
                        }
                        Text(
                            text = stringResource(R.string.err_email_required),
                            style = MaterialTheme.typography.bodyMedium,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                        OutlinedButton(
                            onClick = onRegisterClick,
                            modifier = Modifier.fillMaxWidth().height(48.dp)
                        ) {
                            Text(text = stringResource(R.string.account_login_register))
                        }
                    } else if (canReplyToLetter(current, thread)) {
                        Button(
                            onClick = { onReplyClick(current.characterId) },
                            modifier = Modifier.fillMaxWidth().height(48.dp)
                        ) {
                            Text(text = stringResource(R.string.letter_reply))
                        }
                    } else {
                        Button(
                            onClick = {},
                            enabled = false,
                            modifier = Modifier.fillMaxWidth().height(48.dp)
                        ) {
                            Text(text = stringResource(R.string.letter_reply))
                        }
                        Text(
                            text = stringResource(
                                if (current.status == "in_transit") {
                                    R.string.letter_reply_waiting
                                } else {
                                    R.string.err_unanswered_letter
                                }
                            ),
                            style = MaterialTheme.typography.bodyMedium,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }
                }
            }
        }
    }
}
