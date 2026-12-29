package com.junze.penpal.ui.letters

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Canvas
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
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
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
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.draw.rotate
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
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
import com.junze.penpal.data.api.OpenPathsDto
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
import com.junze.penpal.ui.components.Stamp
import com.junze.penpal.ui.components.PaperRule
import com.junze.penpal.ui.components.Postmark
import com.junze.penpal.ui.components.RuledPaper
import com.junze.penpal.ui.components.countryCodeForCharacterId
import com.junze.penpal.ui.components.currentUserRegionLabel
import com.junze.penpal.ui.components.deliveryStageText
import com.junze.penpal.ui.components.localizedPlaceLabel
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
import com.junze.penpal.ui.theme.characterHandStyle
import com.junze.penpal.ui.theme.userHandStyle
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
     * then fall back to the static points/membership copy instead of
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

    /** Member early-open by choice (P2). On success the cached row is
     * replaced and unlocks refresh; the caller reloads the detail. */
    fun openCharacter(characterId: String, onOpened: () -> Unit = {}) {
        viewModelScope.launch {
            repository.openCharacter(characterId)
                .onSuccess {
                    _notice.value = Notice(R.string.character_opened)
                    repository.getUnlocks().onSuccess { _unlocks.value = it }
                    onOpened()
                }
                .onFailure { _notice.value = it.userNotice() }
        }
    }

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
 * P2: points tiers cover ALL 15 (100 / 300 / 400 … 1600), referrals
 * accelerate the same queue, members may open any pen pal early by
 * choice and premium has everyone open. Nobody is "coming soon"
 * with no path any more. The other 6 (US01, UK01, CA01, AU01, SG01,
 * AI01) are unlocked by default and never appear here.
 */
val UNLOCK_ORDER = listOf(
    "US02", "US03", "US04", "US05", "US06", "UK02", "UK03", "CA02",
    "CA03", "AU02", "AU03", "SG02", "TW01", "TW02", "HK01"
)

/** Every locked pen pal is reachable: 15 points tiers cover the queue. */
const val MAX_EARNABLE_UNLOCKS = 15

/** Fallback thresholds when GET /unlocks omits them (the server's own). */
val DEFAULT_POINTS_THRESHOLDS = listOf(
    100, 300, 400, 500, 600, 700, 800, 900,
    1000, 1100, 1200, 1300, 1400, 1500, 1600
)
val DEFAULT_REFERRAL_MILESTONES = listOf(1, 10, 30, 40, 50)

enum class UnlockHintKind { POINTS, REFERRALS, QUEUE, MEMBER, COMING_SOON }

/**
 * What a locked card / detail page tells the user. [remaining] is the
 * points / people still needed (POINTS / REFERRALS) or the points
 * threshold at which this pen pal opens (QUEUE); unused for MEMBER /
 * COMING_SOON.
 */
data class UnlockHint(val kind: UnlockHintKind, val remaining: Int = 0)

/**
 * The unlock copy for one locked character, from backend fields.
 * - Member (canOpenNow): may open right now, by choice.
 * - Next in line: progress on the nearer of points / referrals.
 * - Further back: the points threshold that opens this pen pal
 *   (backend open_paths wins when present).
 * - No data at all: the static points-or-membership line — progress
 *   is never invented.
 */
fun unlockHintFor(
    characterId: String,
    unlocks: UnlocksDto?,
    canOpenNow: Boolean = false,
    openPaths: OpenPathsDto? = null
): UnlockHint {
    if (canOpenNow || unlocks?.canChooseOpen == true) {
        return UnlockHint(UnlockHintKind.MEMBER)
    }
    val index = UNLOCK_ORDER.indexOf(characterId)
    if (index < 0) return UnlockHint(UnlockHintKind.COMING_SOON)
    val pointsThresholds = unlocks?.thresholds?.get("points")
        ?.filter { it > 0 }?.sorted()?.takeIf { it.isNotEmpty() }
        ?: DEFAULT_POINTS_THRESHOLDS
    val thresholdForThis = openPaths?.pointsThreshold
        ?: pointsThresholds.getOrNull(index)
    if (unlocks == null) {
        return thresholdForThis?.let { UnlockHint(UnlockHintKind.QUEUE, it) }
            ?: UnlockHint(UnlockHintKind.COMING_SOON)
    }
    val entitled = unlocks.entitledCharacterIds?.size
        ?: ((unlocks.pointsUnlocks ?: 0) + (unlocks.referralUnlocks ?: 0))
    if (index > entitled) {
        return thresholdForThis?.let { UnlockHint(UnlockHintKind.QUEUE, it) }
            ?: UnlockHint(UnlockHintKind.COMING_SOON)
    }
    if (index < entitled) {
        // Entitled but the row has not landed in the cache yet: the
        // threshold line stays honest without inventing progress.
        return thresholdForThis?.let { UnlockHint(UnlockHintKind.QUEUE, it) }
            ?: UnlockHint(UnlockHintKind.COMING_SOON)
    }
    // Next in line: nearest remaining milestone on either path.
    val referralMilestones = unlocks.thresholds?.get("referrals")
        ?.filter { it > 0 }?.sorted()?.takeIf { it.isNotEmpty() }
        ?: DEFAULT_REFERRAL_MILESTONES
    val pointsRemaining = openPaths?.pointsRemaining
        ?: unlocks.points?.let { points ->
            pointsThresholds.firstOrNull { it > points }?.minus(points)
        }
    val referralsRemaining = unlocks.referralCount?.let { refs ->
        referralMilestones.firstOrNull { it > refs }?.minus(refs)
    }
    return when {
        pointsRemaining != null && pointsRemaining > 0 &&
            referralsRemaining != null ->
            if (pointsRemaining <= referralsRemaining) {
                UnlockHint(UnlockHintKind.POINTS, pointsRemaining)
            } else {
                UnlockHint(UnlockHintKind.REFERRALS, referralsRemaining)
            }
        pointsRemaining != null && pointsRemaining > 0 ->
            UnlockHint(UnlockHintKind.POINTS, pointsRemaining)
        referralsRemaining != null ->
            UnlockHint(UnlockHintKind.REFERRALS, referralsRemaining)
        else -> thresholdForThis?.let { UnlockHint(UnlockHintKind.QUEUE, it) }
            ?: UnlockHint(UnlockHintKind.COMING_SOON)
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

/** Server write gate with old-backend fallback: monthly-issue
 * listing (current/grace), an established contact, or an existing
 * unlock — the backend computes [CharacterDto.canWrite]; before it
 * existed, [CharacterDto.unlocked] was the whole gate. */
val CharacterDto.canWriteNow: Boolean
    get() = canWrite ?: unlocked

/** The write entry is open only for a writable character AND a
 * registered (email) account — either gate alone keeps it shut. */
fun canWriteToCharacter(character: CharacterDto, isRegistered: Boolean): Boolean =
    character.canWriteNow && isRegistered

/** Localised copy for an [UnlockHint] (used on locked cards and on the
 * locked detail page's disabled write entry). */
@Composable
fun unlockHintText(hint: UnlockHint): String = when (hint.kind) {
    UnlockHintKind.POINTS -> stringResource(R.string.character_unlock_points, hint.remaining)
    UnlockHintKind.REFERRALS -> stringResource(R.string.character_unlock_referrals, hint.remaining)
    UnlockHintKind.QUEUE -> stringResource(R.string.character_unlock_queue, hint.remaining)
    UnlockHintKind.MEMBER -> stringResource(R.string.character_unlock_member_hint)
    UnlockHintKind.COMING_SOON -> stringResource(R.string.character_coming_soon)
}

// ---------- Newspaper pen-pals page (P1 §6.1) ----------

/** Newspaper sections, in print order. Taiwan + Hong Kong share one
 * section and Ari sits alone in "digital space" (plan §6.1). */
enum class PenPalSection { US, UK, CA, AU, SG, TW_HK, DIGITAL }

fun penPalSectionFor(characterId: String): PenPalSection =
    when (countryCodeForCharacterId(characterId)) {
        "US" -> PenPalSection.US
        "UK" -> PenPalSection.UK
        "CA" -> PenPalSection.CA
        "AU" -> PenPalSection.AU
        "SG" -> PenPalSection.SG
        "TW", "HK" -> PenPalSection.TW_HK
        else -> PenPalSection.DIGITAL
    }

/**
 * Group the archive-ordered cast into newspaper sections. Order
 * inside a section never reshuffles as characters unlock (same
 * stability rule as [sortCharactersForDating]); empty sections are
 * omitted rather than printed as empty columns.
 */
fun groupCharactersForNewspaper(
    characters: List<CharacterDto>
): List<Pair<PenPalSection, List<CharacterDto>>> =
    PenPalSection.values().mapNotNull { section ->
        val inSection = characters.filter { penPalSectionFor(it.id) == section }
        if (inSection.isEmpty()) null else section to inSection
    }

@Composable
private fun penPalSectionTitle(section: PenPalSection): String = stringResource(
    when (section) {
        PenPalSection.US -> R.string.penpals_section_us
        PenPalSection.UK -> R.string.penpals_section_uk
        PenPalSection.CA -> R.string.penpals_section_ca
        PenPalSection.AU -> R.string.penpals_section_au
        PenPalSection.SG -> R.string.penpals_section_sg
        PenPalSection.TW_HK -> R.string.penpals_section_tw_hk
        PenPalSection.DIGITAL -> R.string.penpals_section_digital
    }
)

/** Masthead: big title, PEN PALS · EST. 2026, double rule, issue
 * line and the compliance sentence in plain sight (never buried). */
@Composable
private fun PenPalsMasthead(count: Int) {
    Column(
        modifier = Modifier.fillMaxWidth(),
        horizontalAlignment = Alignment.CenterHorizontally
    ) {
        Spacer(modifier = Modifier.height(10.dp))
        Text(
            text = stringResource(R.string.characters_title),
            style = MaterialTheme.typography.displaySmall,
            textAlign = TextAlign.Center
        )
        Spacer(modifier = Modifier.height(2.dp))
        Text(
            text = stringResource(R.string.penpals_masthead_sub),
            style = MaterialTheme.typography.labelMedium,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
            textAlign = TextAlign.Center
        )
        Spacer(modifier = Modifier.height(8.dp))
        HorizontalDivider(
            thickness = 2.5.dp,
            color = MaterialTheme.colorScheme.onSurface
        )
        Spacer(modifier = Modifier.height(3.dp))
        HorizontalDivider(
            thickness = 0.8.dp,
            color = MaterialTheme.colorScheme.onSurface
        )
        Spacer(modifier = Modifier.height(8.dp))
        Text(
            text = stringResource(R.string.penpals_issue_line, count),
            style = MaterialTheme.typography.bodyMedium,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
            textAlign = TextAlign.Center
        )
        Spacer(modifier = Modifier.height(2.dp))
        Text(
            text = stringResource(R.string.penpals_compliance),
            style = MaterialTheme.typography.bodyMedium,
            fontWeight = FontWeight.SemiBold,
            color = MaterialTheme.colorScheme.primary,
            textAlign = TextAlign.Center
        )
    }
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
    var onlyOpen by remember { mutableStateOf(false) }

    // All 21 in archive order, locked included: the newspaper lists
    // everyone; only the right to write is gated (status stamp on
    // the entry), never the right to know who they are.
    val sorted = sortCharactersForDating(characters)
    val visible = if (onlyOpen) sorted.filter { it.canWriteNow } else sorted
    val sections = groupCharactersForNewspaper(visible)

    Scaffold { padding ->
        LazyColumn(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
                .padding(horizontal = PenpalSpacing.page)
        ) {
            item { PenPalsMasthead(count = sorted.size) }
            item {
                // Small filter: whole issue / only those open to letters.
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(vertical = 10.dp),
                    horizontalArrangement = Arrangement.Center,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    TextButton(onClick = { onlyOpen = false }) {
                        Text(
                            text = stringResource(R.string.mailbox_filter_all),
                            fontWeight = if (!onlyOpen) FontWeight.Bold else FontWeight.Normal,
                            color = if (!onlyOpen) {
                                MaterialTheme.colorScheme.primary
                            } else {
                                MaterialTheme.colorScheme.onSurfaceVariant
                            }
                        )
                    }
                    Text(
                        text = "·",
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                    TextButton(onClick = { onlyOpen = true }) {
                        Text(
                            text = stringResource(R.string.penpals_can_write),
                            fontWeight = if (onlyOpen) FontWeight.Bold else FontWeight.Normal,
                            color = if (onlyOpen) {
                                MaterialTheme.colorScheme.primary
                            } else {
                                MaterialTheme.colorScheme.onSurfaceVariant
                            }
                        )
                    }
                }
            }
            // Not registered yet: browse-only status, never an age error.
            if (accountEmail == null) {
                item {
                    Text(
                        text = stringResource(R.string.account_not_logged_in),
                        style = MaterialTheme.typography.bodyMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                        modifier = Modifier.padding(bottom = 8.dp)
                    )
                }
            }
            // A failed load keeps its error on screen with a retry
            // action; cached characters below stay visible, and an
            // empty list shows the error instead of "no pen pals".
            val error = charactersError
            if (error != null) {
                item {
                    PaperCard(
                        containerColor = MaterialTheme.colorScheme.surface,
                        modifier = Modifier.padding(bottom = PenpalSpacing.item)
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
            sections.forEach { (section, inSection) ->
                item(key = "section-$section") {
                    Column(modifier = Modifier.padding(top = 14.dp)) {
                        HorizontalDivider(
                            thickness = 1.6.dp,
                            color = MaterialTheme.colorScheme.onSurface
                        )
                        Spacer(modifier = Modifier.height(6.dp))
                        Text(
                            text = penPalSectionTitle(section),
                            style = MaterialTheme.typography.titleMedium,
                            letterSpacing = 2.sp
                        )
                        Spacer(modifier = Modifier.height(2.dp))
                    }
                }
                items(inSection, key = { it.id }) { character ->
                    CharacterCard(
                        character = character,
                        onClick = { onCharacterClick(character.id) },
                        unlockHint = if (character.canWriteNow) {
                            null
                        } else {
                            unlockHintFor(
                                character.id, unlocks,
                                canOpenNow = character.canOpenNow == true,
                                openPaths = character.openPaths
                            )
                        }
                    )
                }
            }
            item { Spacer(modifier = Modifier.height(20.dp)) }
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

/**
 * Profile fields in the UI language. The backend sends dual fields
 * (Chinese primary + *_en); English mode picks *_en so a cached
 * character never shows Chinese occupation/city/hobbies, and a
 * language switch needs no refetch. Missing *_en (old backend /
 * untranslated import) falls back to the primary field.
 */
val CharacterDto.displayOccupation: String?
    get() = if (Locale.getDefault().language == Locale.ENGLISH.language) {
        occupationEn?.takeIf { it.isNotBlank() } ?: occupation
    } else occupation

val CharacterDto.displayCity: String?
    get() = if (Locale.getDefault().language == Locale.ENGLISH.language) {
        cityEn?.takeIf { it.isNotBlank() } ?: city
    } else city

val CharacterDto.displayPersonality: String?
    get() = if (Locale.getDefault().language == Locale.ENGLISH.language) {
        personalityEn?.takeIf { it.isNotBlank() } ?: personality
    } else personality

val CharacterDto.displayHobbies: List<String>?
    get() = if (Locale.getDefault().language == Locale.ENGLISH.language) {
        hobbiesEn?.takeIf { it.isNotEmpty() } ?: hobbies
    } else hobbies

val CharacterDto.displayTopics: List<String>?
    get() = if (Locale.getDefault().language == Locale.ENGLISH.language) {
        topicsEn?.takeIf { it.isNotEmpty() } ?: topics
    } else topics

/** List separator in the UI language. */
fun listSeparator(): String =
    if (Locale.getDefault().language == Locale.ENGLISH.language) ", " else "、"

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
 * The photo layers for a character. P2: the backend photo_layers
 * (life1/life2/life3, Ari's two abstract images, future candid
 * stock) with per-user opened state are authoritative. Only an old
 * backend without layers falls back to the photos list.
 */
fun CharacterDto.photoSlots(): List<CharacterPhotoDto> {
    // Received photos only: a layer shows once it has actually
    // travelled with a reply to this user. Unreceived layers are
    // never placeholdered or counted down — the album simply does
    // not mention them yet.
    val layers = photoLayers?.takeIf { it.isNotEmpty() }
        ?: photos ?: emptyList()
    return layers.filter { it.opened == true && !it.photoUrl.isNullOrBlank() }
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

/** Stamp-style avatar: white photo-paper border with perforated
 * edges punched in the page colour, like a stamp pasted in. */
@Composable
fun StampAvatar(character: CharacterDto, size: androidx.compose.ui.unit.Dp) {
    val paper = MaterialTheme.colorScheme.background
    Box(
        modifier = Modifier
            .size(size)
            .background(PhotoPaperWhite)
            .padding(4.dp)
    ) {
        CharacterAvatar(character = character, size = size - 8.dp)
        Canvas(modifier = Modifier.matchParentSize()) {
            val step = 7.dp.toPx()
            val r = 2.2.dp.toPx()
            var x = step / 2
            while (x < this.size.width) {
                drawCircle(paper, r, Offset(x, -4.dp.toPx()))
                drawCircle(paper, r, Offset(x, this.size.height + 4.dp.toPx()))
                x += step
            }
            var y = step / 2
            while (y < this.size.height) {
                drawCircle(paper, r, Offset(-4.dp.toPx(), y))
                drawCircle(paper, r, Offset(this.size.width + 4.dp.toPx(), y))
                y += step
            }
        }
    }
}

/**
 * Postmark-style status stamp: 可通信 in cinnabar / 待开放 in ink
 * grey. Locked entries are NOT greyed out and carry NO lock icon —
 * what is gated is the right to write, not the listing itself
 * (plan §6.1: "暂未通邮", not a paywall).
 */
/** Issue-aware stamp: 已通信 (permanent contact) outranks 本期刊登 /
 * 补寄期, which outrank 往期. Falls back to the plain can-write stamp
 * on an old backend (no issueStatus). */
@Composable
fun PenPalStatusStamp(
    character: CharacterDto,
    modifier: Modifier = Modifier,
    /** Card mode: small translucent stamp anchored in the blank
     * strip above the name (top-right of the card), never over
     * the name text itself (user call, 2026-12-29). */
    watermark: Boolean = false
) {
    val res = when {
        character.communicated == true -> R.string.issue_communicated
        character.issueStatus == "current" -> R.string.issue_current
        character.issueStatus == "grace" -> R.string.issue_grace
        character.issueStatus == "archive" && !character.canWriteNow ->
            R.string.issue_archive
        character.canWriteNow -> R.string.penpals_can_write
        else -> R.string.penpals_not_yet
    }
    val color = if (character.canWriteNow) {
        MaterialTheme.colorScheme.primary
    } else {
        MaterialTheme.colorScheme.onSurfaceVariant
    }
    Text(
        text = stringResource(res),
        softWrap = false,
        style = if (watermark) {
            MaterialTheme.typography.labelSmall.copy(
                fontSize = 10.sp, lineHeight = 12.sp
            )
        } else {
            MaterialTheme.typography.labelMedium
        },
        fontWeight = FontWeight.Bold,
        color = color,
        modifier = modifier
            .alpha(if (watermark) 0.55f else 1f)
            .border(BorderStroke(1.2.dp, color), RoundedCornerShape(2.dp))
            .padding(
                horizontal = if (watermark) 5.dp else 6.dp,
                vertical = if (watermark) 1.dp else 2.dp
            )
    )
}

@Composable
fun PenPalStatusStamp(canWrite: Boolean, modifier: Modifier = Modifier) {
    val color = if (canWrite) {
        MaterialTheme.colorScheme.primary
    } else {
        MaterialTheme.colorScheme.onSurfaceVariant
    }
    Text(
        text = stringResource(
            if (canWrite) R.string.penpals_can_write else R.string.penpals_not_yet
        ),
        softWrap = false,
        style = MaterialTheme.typography.labelMedium,
        fontWeight = FontWeight.Bold,
        color = color,
        modifier = modifier
            .border(BorderStroke(1.2.dp, color), RoundedCornerShape(2.dp))
            .padding(horizontal = 6.dp, vertical = 2.dp)
    )
}

/**
 * One newspaper pen-pal entry: stamp avatar + No. number on the
 * left; name, age · occupation · city, motto in the character's own
 * hand, hobbies, and the status stamp with how it opens. No card
 * fill — print rules and type sizes carry the hierarchy.
 */
@Composable
fun CharacterCard(
    character: CharacterDto,
    onClick: () -> Unit,
    /** Null = open to letters; non-null = not yet open, with the
     * small print saying how it opens. The entry stays fully
     * legible and clickable either way. */
    unlockHint: UnlockHint? = null
) {
    val canWrite = unlockHint == null
    Column(
        modifier = Modifier
            .fillMaxWidth()
            .clickable(onClick = onClick)
            .padding(vertical = 12.dp)
    ) {
        Row(horizontalArrangement = Arrangement.spacedBy(14.dp)) {
            // Fixed width: the AI label under the avatar is long in
            // English ("AI-generated · Fictional character"); left
            // wrap-content it widens this column and squeezes the
            // text column into a narrow strip. The label wraps
            // inside 92dp instead.
            Column(
                horizontalAlignment = Alignment.CenterHorizontally,
                modifier = Modifier.width(92.dp)
            ) {
                StampAvatar(character = character, size = 64.dp)
                Spacer(modifier = Modifier.height(4.dp))
                Text(
                    text = stringResource(R.string.penpals_no, character.id),
                    style = MaterialTheme.typography.labelSmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
                Spacer(modifier = Modifier.height(2.dp))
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
                // Status stamp sits in its own blank strip above
                // the name, anchored top-right, horizontal (tilt
                // clipped its top edge — user screenshot). Margins
                // inside the strip keep it fully visible; it never
                // overlays the name text, so long names stay fully
                // legible in both languages.
                Box(
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(26.dp)
                        .padding(top = 2.dp, end = 2.dp)
                ) {
                    PenPalStatusStamp(
                        character = character,
                        watermark = true,
                        modifier = Modifier.align(Alignment.CenterEnd)
                    )
                }
                Row(
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Text(
                        text = character.name,
                        style = MaterialTheme.typography.titleMedium
                    )
                    if (character.isAiPersonaCharacter) {
                        AiPersonaBadge()
                    }
                }
                Spacer(modifier = Modifier.height(3.dp))
                Text(
                    text = listOfNotNull(
                        displayGender(character.gender),
                        character.age?.let { stringResource(R.string.character_age, it) },
                        character.displayOccupation,
                        character.displayCity
                    ).joinToString(" · "),
                    style = MaterialTheme.typography.bodyMedium,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
                character.motto?.takeIf { it.isNotBlank() }?.let { motto ->
                    Spacer(modifier = Modifier.height(4.dp))
                    Text(
                        text = "“$motto”",
                        style = characterHandStyle(character.id, motto, sizeSp = 20),
                        color = if (character.isAiPersonaCharacter) {
                            AiPersonaBlueGrey
                        } else {
                            MaterialTheme.colorScheme.onSurface
                        },
                        maxLines = 2
                    )
                }
                if (!character.displayHobbies.isNullOrEmpty()) {
                    Spacer(modifier = Modifier.height(3.dp))
                    Text(
                        text = stringResource(
                            R.string.character_hobbies,
                            character.displayHobbies!!.joinToString(listSeparator())
                        ),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                        maxLines = 1
                    )
                }
                if (!canWrite) {
                    Spacer(modifier = Modifier.height(4.dp))
                    unlockHint?.let { hint ->
                        Text(
                            text = unlockHintText(hint),
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }
                }
            }
        }
        Spacer(modifier = Modifier.height(12.dp))
        HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant)
    }
}

// ---------- Character detail + thread (P1 §6.2) ----------

/**
 * Photo layers: avatar public; life photos travel with a reply
 * when intimacy and the letter's content make the moment right —
 * never at a fixed reply count and never announced in advance.
 * Visibility is the backend per-user `opened` field (actually
 * received); the client never judges from reply counts.
 */
fun photoLayerOpened(
    photo: CharacterPhotoDto,
    replyCount: Int = 0,
    slotIndex: Int = 0,
    isAiPersona: Boolean = false
): Boolean = photo.opened == true

/** Caption in the UI language (backend sends both). */
fun photoCaption(photo: CharacterPhotoDto): String? {
    val en = Locale.getDefault().language == Locale.ENGLISH.language
    return (if (en) photo.captionEn ?: photo.caption
            else photo.caption ?: photo.captionEn)
        ?.takeIf { it.isNotBlank() }
}

/** Photos actually enclosed in this thread, deduped by photo id —
 * the album gathers what arrived with letters. */
fun enclosedPhotosInThread(thread: List<LetterDto>): List<CharacterPhotoDto> =
    thread.mapNotNull { it.enclosedPhoto }
        .distinctBy { it.photoId ?: it.photoUrl }

/** Delivered replies in a thread (in-transit replies do not count:
 * the photo travels with the letter, so it counts on arrival). */
fun deliveredReplyCount(thread: List<LetterDto>): Int =
    thread.count { it.direction == "ai" && it.status != "in_transit" }

/**
 * A print tucked into a letter / album: white border, slight tilt,
 * handwritten caption, scene tag and the AI label. Tap enlarges
 * (the dialog keeps the AI label — compliance surface).
 */
@Composable
fun EnclosedPhotoCard(
    characterId: String,
    photo: CharacterPhotoDto,
    tilt: Float = -1f,
    modifier: Modifier = Modifier
) {
    var zoomed by remember(photo.photoId, photo.photoUrl) { mutableStateOf(false) }
    val photoUrl = resolvePhotoUrl(photo.photoUrl)
    var photoFailed by remember(photoUrl) { mutableStateOf(false) }
    val showReal = photoUrl != null && photo.isPlaceholder != true && !photoFailed
    val caption = photoCaption(photo)
    Column(
        modifier = modifier
            .rotate(tilt)
            .background(PhotoPaperWhite)
            .border(1.dp, MaterialTheme.colorScheme.outlineVariant)
            .clickable(enabled = showReal) { zoomed = true }
            .padding(10.dp),
        horizontalAlignment = Alignment.CenterHorizontally
    ) {
        if (showReal) {
            AsyncImage(
                model = ImageRequest.Builder(LocalContext.current)
                    .data(photoUrl)
                    .crossfade(true)
                    .build(),
                contentDescription = photo.scene
                    ?: stringResource(R.string.letter_photo_enclosed),
                contentScale = ContentScale.Crop,
                modifier = Modifier
                    .fillMaxWidth()
                    .aspectRatio(4f / 3f),
                onError = { photoFailed = true }
            )
            Spacer(modifier = Modifier.height(8.dp))
        }
        if (caption != null) {
            Text(
                text = caption,
                style = characterHandStyle(characterId, caption, sizeSp = 20),
                color = MaterialTheme.colorScheme.onSurface,
                textAlign = TextAlign.Center
            )
            Spacer(modifier = Modifier.height(4.dp))
        }
        Row(
            horizontalArrangement = Arrangement.spacedBy(8.dp),
            verticalAlignment = Alignment.CenterVertically
        ) {
            PostmarkLabel(
                text = photo.label
                    ?: stringResource(R.string.character_ai_label)
            )
            photo.scene?.takeIf { it.isNotBlank() }?.let { scene ->
                Text(
                    text = scene,
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }
            if (showReal) {
                Text(
                    text = stringResource(R.string.letter_photo_tap_zoom),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }
        }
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
    if (zoomed && showReal) {
        AlertDialog(
            onDismissRequest = { zoomed = false },
            confirmButton = {
                TextButton(onClick = { zoomed = false }) {
                    Text(text = stringResource(R.string.letter_photo_close))
                }
            },
            title = {
                Text(
                    text = photo.scene
                        ?: stringResource(R.string.letter_photo_enclosed)
                )
            },
            text = {
                Column(horizontalAlignment = Alignment.CenterHorizontally) {
                    AsyncImage(
                        model = ImageRequest.Builder(LocalContext.current)
                            .data(photoUrl)
                            .crossfade(true)
                            .build(),
                        contentDescription = photo.scene
                            ?: stringResource(R.string.letter_photo_enclosed),
                        contentScale = ContentScale.Fit,
                        modifier = Modifier.fillMaxWidth()
                    )
                    Spacer(modifier = Modifier.height(8.dp))
                    if (caption != null) {
                        Text(
                            text = caption,
                            style = characterHandStyle(
                                characterId, caption, sizeSp = 20
                            ),
                            textAlign = TextAlign.Center
                        )
                        Spacer(modifier = Modifier.height(6.dp))
                    }
                    PostmarkLabel(
                        text = photo.label
                            ?: stringResource(R.string.character_ai_label)
                    )
                }
            }
        )
    }
}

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
    val scope = rememberCoroutineScope()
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

    val current = character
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
        },
        // Write entry pinned to the bottom, always reachable however
        // far the entry has scrolled (plan §6.2).
        bottomBar = {
            if (current != null) {
                Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .background(MaterialTheme.colorScheme.background)
                        .padding(horizontal = PenpalSpacing.page, vertical = 10.dp),
                    verticalArrangement = Arrangement.spacedBy(6.dp)
                ) {
                    when {
                        !current.canWriteNow -> {
                            PenPalStatusStamp(character = current)
                            Text(
                                text = unlockHintText(
                                    unlockHintFor(
                                        current.id, unlocks,
                                        canOpenNow = current.canOpenNow == true,
                                        openPaths = current.openPaths
                                    )
                                ),
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                            if (current.canOpenNow == true && isRegistered) {
                                // Member early-open by choice (P2):
                                // permanent grant, then write at once.
                                Button(
                                    onClick = {
                                        viewModel.openCharacter(current.id) {
                                            scope.launch {
                                                character =
                                                    viewModel.loadCharacter(current.id)
                                            }
                                        }
                                    },
                                    modifier = Modifier.fillMaxWidth().height(48.dp)
                                ) {
                                    Text(
                                        text = stringResource(
                                            R.string.character_open_now
                                        )
                                    )
                                }
                            }
                        }
                        isRegistered -> {
                            // Active pen pals are unlimited on every
                            // tier: write directly, no switch step.
                            Button(
                                onClick = onWriteClick,
                                modifier = Modifier.fillMaxWidth()
                                    .height(48.dp)
                            ) {
                                Text(
                                    text = stringResource(
                                        R.string.character_write
                                    )
                                )
                            }
                        }
                        else -> {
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
            }
        }
    ) { padding ->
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
        val replyCount = deliveredReplyCount(thread)
        LazyColumn(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
                .padding(horizontal = PenpalSpacing.page)
        ) {
            item { Spacer(modifier = Modifier.height(4.dp)) }
            // ---- The newspaper entry, enlarged ----
            item {
                Column {
                    Row(horizontalArrangement = Arrangement.spacedBy(16.dp)) {
                        // Fixed width, same reason as the list card:
                        // the long English AI label must wrap here,
                        // not widen the column and squeeze the text.
                        Column(
                            horizontalAlignment = Alignment.CenterHorizontally,
                            modifier = Modifier.width(116.dp)
                        ) {
                            StampAvatar(character = current, size = 104.dp)
                            Spacer(modifier = Modifier.height(5.dp))
                            Text(
                                text = stringResource(R.string.penpals_no, current.id),
                                style = MaterialTheme.typography.labelSmall,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                            Spacer(modifier = Modifier.height(3.dp))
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
                                    style = MaterialTheme.typography.headlineSmall,
                                    modifier = Modifier.weight(1f, fill = false)
                                )
                                if (current.isAiPersonaCharacter) {
                                    AiPersonaBadge()
                                }
                            }
                            Spacer(modifier = Modifier.height(4.dp))
                            Text(
                                text = listOfNotNull(
                                    displayGender(current.gender),
                                    current.age?.let {
                                        stringResource(R.string.character_age, it)
                                    },
                                    current.displayOccupation,
                                    current.displayCity
                                ).joinToString(" · "),
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                            Spacer(modifier = Modifier.height(6.dp))
                            PenPalStatusStamp(character = current)
                            if (!current.canWriteNow) {
                                Spacer(modifier = Modifier.height(4.dp))
                                Text(
                                    text = unlockHintText(
                                        unlockHintFor(
                                            current.id, unlocks,
                                            canOpenNow = current.canOpenNow == true,
                                            openPaths = current.openPaths
                                        )
                                    ),
                                    style = MaterialTheme.typography.bodySmall,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant
                                )
                            }
                        }
                    }
                    current.motto?.takeIf { it.isNotBlank() }?.let { motto ->
                        Spacer(modifier = Modifier.height(14.dp))
                        Text(
                            text = "“$motto”",
                            style = characterHandStyle(current.id, motto, sizeSp = 26),
                            color = if (current.isAiPersonaCharacter) {
                                AiPersonaBlueGrey
                            } else {
                                MaterialTheme.colorScheme.onSurface
                            }
                        )
                    }
                    Spacer(modifier = Modifier.height(12.dp))
                    HorizontalDivider(
                        thickness = 1.6.dp,
                        color = MaterialTheme.colorScheme.onSurface
                    )
                    Spacer(modifier = Modifier.height(3.dp))
                    HorizontalDivider(color = MaterialTheme.colorScheme.onSurface)
                }
            }
            // ---- About / topics as newspaper columns ----
            item {
                Column(modifier = Modifier.padding(top = 14.dp)) {
                    Text(
                        text = stringResource(R.string.character_about),
                        style = MaterialTheme.typography.titleMedium,
                        letterSpacing = 2.sp
                    )
                    current.displayPersonality?.takeIf { it.isNotBlank() }?.let {
                        Spacer(modifier = Modifier.height(6.dp))
                        Text(text = it, style = MaterialTheme.typography.bodyLarge)
                    }
                    if (!current.displayHobbies.isNullOrEmpty()) {
                        Spacer(modifier = Modifier.height(8.dp))
                        Text(
                            text = stringResource(
                                R.string.character_hobbies,
                                current.displayHobbies!!.joinToString(listSeparator())
                            ),
                            style = MaterialTheme.typography.bodyMedium,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }
                    if (!current.displayTopics.isNullOrEmpty()) {
                        Spacer(modifier = Modifier.height(14.dp))
                        Text(
                            text = stringResource(R.string.character_topics_title),
                            style = MaterialTheme.typography.titleMedium,
                            letterSpacing = 2.sp
                        )
                        Spacer(modifier = Modifier.height(6.dp))
                        Text(
                            text = current.displayTopics!!.joinToString(listSeparator()),
                            style = MaterialTheme.typography.bodyLarge
                        )
                    }
                }
            }
            // ---- Correspondence first (returning readers look for
            // their letters before the photos) ----
            item {
                Column(modifier = Modifier.padding(top = 20.dp)) {
                    HorizontalDivider(
                        thickness = 1.6.dp,
                        color = MaterialTheme.colorScheme.onSurface
                    )
                    Spacer(modifier = Modifier.height(8.dp))
                    Text(
                        text = stringResource(R.string.character_thread_count, thread.size),
                        style = MaterialTheme.typography.titleMedium,
                        letterSpacing = 2.sp
                    )
                    if (thread.isEmpty()) {
                        Spacer(modifier = Modifier.height(8.dp))
                        Text(
                            text = stringResource(R.string.character_thread_empty_first),
                            style = MaterialTheme.typography.bodyLarge,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }
                }
            }
            items(thread, key = { it.id }) { letter ->
                LetterRow(letter = letter, onClick = { onLetterClick(letter.id) })
            }
            // ---- Album: only photos actually received (enclosed
            // with a reply). Nothing received yet = no section at
            // all: no placeholders, no countdown, no preview. ----
            val receivedPhotos = (
                enclosedPhotosInThread(thread) +
                    current.photoSlots()
                ).distinctBy { it.photoId ?: it.photoUrl }
            if (receivedPhotos.isNotEmpty()) {
                item {
                    Column(modifier = Modifier.padding(top = 20.dp)) {
                        HorizontalDivider(
                            thickness = 1.6.dp,
                            color = MaterialTheme.colorScheme.onSurface
                        )
                        Spacer(modifier = Modifier.height(8.dp))
                        Text(
                            text = stringResource(
                                R.string.character_photos_from
                            ),
                            style = MaterialTheme.typography.titleMedium,
                            letterSpacing = 2.sp
                        )
                        Spacer(modifier = Modifier.height(10.dp))
                    }
                }
                items(receivedPhotos.withIndex().toList()) { (index, photo) ->
                    EnclosedPhotoCard(
                        characterId = current.id,
                        photo = photo,
                        tilt = if (index % 2 == 0) -1f else 1f,
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(bottom = PenpalSpacing.item)
                    )
                }
            }
            item { Spacer(modifier = Modifier.height(16.dp)) }
        }
    }
}

/**
 * Mini-envelope row for the correspondence list: direction, date,
 * delivery stage / expected reply — no body preview, an envelope
 * does not spoil the letter.
 */
@Composable
fun LetterRow(letter: LetterDto, onClick: () -> Unit) {
    val received = letter.direction == "ai"
    val unread = received && (letter.userReadAt ?: letter.readAt).isNullOrBlank()
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .clickable(onClick = onClick)
            .padding(vertical = 10.dp),
        horizontalArrangement = Arrangement.spacedBy(12.dp),
        verticalAlignment = Alignment.CenterVertically
    ) {
        // Mini envelope glyph with the destination stamp corner.
        Box(
            modifier = Modifier
                .size(width = 54.dp, height = 38.dp)
                .background(MaterialTheme.colorScheme.surface)
                .border(1.dp, MaterialTheme.colorScheme.outlineVariant)
        ) {
            Canvas(modifier = Modifier.matchParentSize()) {
                val line = androidx.compose.ui.graphics.Color.Gray.copy(alpha = 0.45f)
                drawLine(line, Offset(0f, 0f),
                    Offset(size.width / 2, size.height * 0.55f), 1.dp.toPx())
                drawLine(line, Offset(size.width, 0f),
                    Offset(size.width / 2, size.height * 0.55f), 1.dp.toPx())
            }
            Stamp(
                characterId = letter.characterId,
                modifier = Modifier
                    .align(Alignment.TopEnd)
                    .padding(3.dp),
                width = 13.dp,
                height = 16.dp
            )
            if (unread) {
                Box(
                    modifier = Modifier
                        .align(Alignment.Center)
                        .size(12.dp)
                        .clip(RoundedCornerShape(50))
                        .background(MaterialTheme.colorScheme.primary)
                )
            }
        }
        Column(modifier = Modifier.weight(1f)) {
            Row(
                horizontalArrangement = Arrangement.spacedBy(8.dp),
                verticalAlignment = Alignment.CenterVertically
            ) {
                Text(
                    text = if (received) {
                        stringResource(R.string.letter_from_friend)
                    } else {
                        stringResource(R.string.letter_from_me)
                    },
                    style = MaterialTheme.typography.labelLarge,
                    color = MaterialTheme.colorScheme.primary,
                    fontWeight = if (unread) FontWeight.Bold else FontWeight.Medium
                )
                if (received && letter.aiGenerated == true) {
                    PostmarkLabel(text = stringResource(R.string.letter_ai_label))
                }
            }
            Spacer(modifier = Modifier.height(2.dp))
            Text(
                text = listOfNotNull(
                    stringResource(
                        R.string.home_sent_time,
                        formatDateTimeShanghai(letter.createdAt)
                    ).takeIf { !letter.createdAt.isNullOrBlank() },
                    letterReadLine(letter).takeIf { it.isNotBlank() },
                    expectedReplyText(letter.expectedReplyAt, letter.replyDueAt)
                        .takeIf { it.isNotBlank() && letter.direction == "user" }
                ).joinToString(" · "),
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )
            deliveryStageText(letter).takeIf { it.isNotBlank() }?.let { stage ->
                Spacer(modifier = Modifier.height(2.dp))
                Text(
                    text = stage,
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.primary
                )
            }
        }
    }
    HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant)
}

// ---------- Write a letter (P1 §5: letter paper + posting) ----------

class WriteLetterViewModel(
    private val repository: PenpalRepository,
    private val settings: SettingsStore
) : ViewModel() {

    /** Cast lookup for the letter-paper header + post box country. */
    val characters: StateFlow<List<CharacterDto>> = repository.characters
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), emptyList())

    /** Virtual-world name, prefilled as the signature. */
    val displayName: StateFlow<String?> = settings.displayName
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), null)

    /** App reduce-motion switch (system setting honoured in the UI). */
    val reduceMotion: StateFlow<Boolean> = settings.reduceMotion
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), false)

    private val _isSending = MutableStateFlow(false)
    val isSending: StateFlow<Boolean> = _isSending

    private val _notice = MutableStateFlow<Notice?>(null)
    val notice: StateFlow<Notice?> = _notice

    /** The letter just sent (null until a send succeeds). The write
     * screen returns to the timeline once the posting animation has
     * finished (or been skipped) — the new letter is already in Room
     * (sendLetter inserts it), so the landing screen shows it in the
     * in-transit section with its expected reply date. */
    private val _sentLetter = MutableStateFlow<LetterDto?>(null)
    val sentLetter: StateFlow<LetterDto?> = _sentLetter

    /** Crisis hotlines to show immediately (send success OR rejection). */
    private val _crisisResources = MutableStateFlow<List<CrisisResourceDto>?>(null)
    val crisisResources: StateFlow<List<CrisisResourceDto>?> = _crisisResources

    fun clearCrisisResources() {
        _crisisResources.value = null
    }

    /** Local draft (encrypted at rest in SettingsStore). */
    fun draft(characterId: String) = settings.draftLetter(characterId)

    fun saveDraft(characterId: String, text: String) {
        viewModelScope.launch { settings.saveDraftLetter(characterId, text) }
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
                    // Hotlines FIRST, then the sent signal: the UI
                    // must never navigate away in the gap between
                    // "sent" and "crisis" (plan §5.2: crisis first,
                    // no animation, no landing before the dialog).
                    if (!it.crisisResources.isNullOrEmpty()) {
                        _crisisResources.value = it.crisisResources
                    }
                    settings.clearDraftLetter(characterId)
                    _sentLetter.value = it
                }
                .onFailure {
                    val (notice, resources) = it.noticeAndCrisisResources()
                    if (!resources.isNullOrEmpty()) {
                        _crisisResources.value = resources
                    }
                    _notice.value = notice
                    // A failed send can mean the server already holds a
                    // letter we have not cached (e.g. the 409
                    // pull the timeline so Home
                    // shows it with its delivery status + expected reply
                    // time instead of "还没有信". The draft is kept.
                    runCatching { repository.refreshLetters() }
                }
            _isSending.value = false
        }
    }

    fun clearNotice() {
        _notice.value = null
    }
}

/** System "remove animations" (animator duration scale 0). */
private fun systemReduceMotion(context: android.content.Context): Boolean =
    try {
        android.provider.Settings.Global.getFloat(
            context.contentResolver,
            android.provider.Settings.Global.ANIMATOR_DURATION_SCALE,
            1f
        ) == 0f
    } catch (_: Exception) {
        false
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
    var signature by remember { mutableStateOf("") }
    var draftLoaded by remember { mutableStateOf(false) }
    var draftRestored by remember { mutableStateOf(false) }
    var draftSavedTick by remember { mutableStateOf(false) }
    // Posting-animation state machine: the animation runs in
    // parallel with the network and never waits for it; navigation
    // waits for BOTH the send result and (animation done OR skipped),
    // and a crisis response cuts straight to the hotline dialog.
    var posting by remember { mutableStateOf(false) }
    var animDone by remember { mutableStateOf(false) }
    var skipped by remember { mutableStateOf(false) }
    var postFailed by remember { mutableStateOf(false) }
    var failedMessage by remember { mutableStateOf<Notice?>(null) }
    var restartKey by remember { mutableStateOf(0) }

    val isSending by viewModel.isSending.collectAsState()
    val notice by viewModel.notice.collectAsState()
    val sentLetter by viewModel.sentLetter.collectAsState()
    val crisisResources by viewModel.crisisResources.collectAsState()
    val characters by viewModel.characters.collectAsState()
    val displayName by viewModel.displayName.collectAsState()
    val appReduceMotion by viewModel.reduceMotion.collectAsState()
    val context = LocalContext.current
    val reduceMotion = appReduceMotion || remember { systemReduceMotion(context) }
    val character = characters.firstOrNull { it.id == characterId }

    // Restore the local draft once; prefill the signature.
    LaunchedEffect(characterId) {
        val draft = viewModel.draft(characterId).first()
        if (!draft.isNullOrBlank()) {
            text = draft
            draftRestored = true
        }
        draftLoaded = true
    }
    LaunchedEffect(displayName) {
        if (signature.isBlank()) signature = displayName.orEmpty()
    }
    // Debounced draft save. Never resurrect a draft after a
    // successful send cleared it.
    LaunchedEffect(text, draftLoaded) {
        if (!draftLoaded || sentLetter != null) return@LaunchedEffect
        kotlinx.coroutines.delay(700)
        if (sentLetter == null) {
            viewModel.saveDraft(characterId, text)
            if (text.isNotBlank()) draftSavedTick = true
        }
    }

    // Crisis: hotlines first. Cut the animation wherever it is and
    // hold navigation until the dialog is dismissed.
    LaunchedEffect(crisisResources) {
        if (!crisisResources.isNullOrEmpty()) {
            posting = false
            animDone = true
        }
    }
    // Failure: the envelope stays unposted with retry. The specific
    // error is carried into the failed state, not a bare snackbar.
    LaunchedEffect(notice, isSending, posting) {
        if (posting && notice != null && !isSending && sentLetter == null &&
            crisisResources.isNullOrEmpty()
        ) {
            failedMessage = notice
            postFailed = true
            viewModel.clearNotice()
        }
    }
    // Land on the timeline only when sent AND (animation finished
    // or skipped) AND no hotline dialog is up. The ViewModel dies
    // with its back-stack entry, so this cannot fire twice.
    LaunchedEffect(sentLetter, animDone, skipped, crisisResources) {
        if (sentLetter != null && (animDone || skipped) &&
            crisisResources.isNullOrEmpty()
        ) {
            onSent()
        }
    }
    BackHandler(enabled = posting && !postFailed) { skipped = true }

    fun startPosting() {
        postFailed = false
        failedMessage = null
        animDone = false
        skipped = false
        restartKey += 1
        posting = true
        // The signature is part of the letter, not decoration: it
        // travels at the foot of the body (unless already there).
        val sig = signature.trim()
        val body = if (sig.isEmpty() || text.trimEnd().endsWith(sig) ||
            text.length + sig.length + 2 > MAX_LETTER_CHARS
        ) {
            text
        } else {
            text.trimEnd() + "\n\n" + sig
        }
        viewModel.send(characterId, body)
    }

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

    if (posting) {
        PostingAnimation(
            characterId = characterId,
            characterName = character?.name ?: characterId,
            characterCity = character?.displayCity,
            reduceMotion = reduceMotion,
            failed = postFailed,
            skipped = skipped && sentLetter == null,
            restartKey = restartKey,
            onSkip = { skipped = true },
            onAnimationDone = { animDone = true },
            onRetry = { startPosting() },
            onBackToDraft = {
                posting = false
                postFailed = false
            },
            failedMessage = failedMessage?.let {
                stringResource(it.resId, *it.args.toTypedArray())
            }
        )
        return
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
                style = MaterialTheme.typography.bodyMedium,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )
            // ---- One sheet of ruled letter paper, same as reading ----
            PaperCard(
                containerColor = MaterialTheme.colorScheme.surface,
                modifier = Modifier.weight(1f)
            ) {
                RuledPaper(modifier = Modifier.fillMaxSize()) {
                    Column(
                        modifier = Modifier
                            .fillMaxSize()
                            .verticalScroll(rememberScrollState())
                            .padding(PenpalSpacing.card)
                    ) {
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.Top
                        ) {
                            Text(
                                text = stringResource(
                                    R.string.letter_write_to,
                                    listOfNotNull(
                                        character?.name,
                                        character?.displayCity?.takeIf { it.isNotBlank() }
                                    ).joinToString(" · ").ifBlank { characterId }
                                ),
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                                modifier = Modifier.weight(1f)
                            )
                            Text(
                                text = formatDateShanghai(
                                    java.time.Instant.now().toString()
                                ),
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                        }
                        Spacer(modifier = Modifier.height(6.dp))
                        PaperRule()
                        Spacer(modifier = Modifier.height(10.dp))
                        Box(modifier = Modifier.fillMaxWidth()) {
                            if (text.isEmpty()) {
                                Text(
                                    text = stringResource(R.string.letter_hint),
                                    style = LetterBodyStyle,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant
                                        .copy(alpha = 0.65f)
                                )
                            }
                            BasicTextField(
                                value = text,
                                onValueChange = {
                                    if (it.length <= MAX_LETTER_CHARS) text = it
                                },
                                textStyle = LetterBodyStyle.copy(
                                    color = MaterialTheme.colorScheme.onSurface
                                ),
                                cursorBrush = androidx.compose.ui.graphics.SolidColor(
                                    MaterialTheme.colorScheme.primary
                                ),
                                // Grows with the letter inside the
                                // scrolling sheet; min height keeps a
                                // comfortable tap target when empty.
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .heightIn(min = 260.dp)
                            )
                        }
                        Spacer(modifier = Modifier.height(PenpalSpacing.item))
                        // Signature block after the body (scrolls with
                        // the sheet, never pinned over clipped text),
                        // right-aligned in the user's own hand; editable.
                        Column(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalAlignment = Alignment.End
                        ) {
                            HorizontalDivider(
                                modifier = Modifier.width(140.dp),
                                color = MaterialTheme.colorScheme.outlineVariant
                            )
                            Box(modifier = Modifier.width(180.dp)) {
                                if (signature.isEmpty()) {
                                    Text(
                                        text = stringResource(R.string.letter_signature_hint),
                                        style = userHandStyle(
                                            stringResource(R.string.letter_signature_hint),
                                            sizeSp = 20
                                        ),
                                        color = MaterialTheme.colorScheme.onSurfaceVariant
                                            .copy(alpha = 0.6f),
                                        textAlign = TextAlign.End,
                                        modifier = Modifier.fillMaxWidth()
                                    )
                                }
                                BasicTextField(
                                    value = signature,
                                    onValueChange = { if (it.length <= 40) signature = it },
                                    textStyle = userHandStyle(signature, sizeSp = 22).copy(
                                        color = MaterialTheme.colorScheme.onSurface,
                                        textAlign = TextAlign.End
                                    ),
                                    cursorBrush = androidx.compose.ui.graphics.SolidColor(
                                        MaterialTheme.colorScheme.primary
                                    ),
                                    singleLine = true,
                                    modifier = Modifier.fillMaxWidth()
                                )
                            }
                        }
                    }
                }
            }
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Text(
                    text = when {
                        draftRestored && text.isNotBlank() ->
                            stringResource(R.string.letter_draft_restored)
                        draftSavedTick && text.isNotBlank() ->
                            stringResource(R.string.letter_draft_saved)
                        else -> ""
                    },
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
                Text(
                    text = stringResource(R.string.letter_chars, text.length),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }
            Button(
                onClick = { startPosting() },
                enabled = text.isNotBlank() && !isSending,
                modifier = Modifier.fillMaxWidth().height(48.dp)
            ) {
                Text(text = stringResource(R.string.letter_seal_and_post))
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

    fun expedite() {
        val current = _letter.value ?: return
        viewModelScope.launch {
            repository.expediteLetter(current.id)
                .onSuccess {
                    _letter.value = it.letter ?: repository.getLetter(current.id)
                    repository.refreshLetters()
                }
                .onFailure { _notice.value = it.userNotice() }
        }
    }

    fun clearNotice() {
        _notice.value = null
    }

    /** The thread for one character (oldest first). */
    fun thread(characterId: String) = repository.lettersForCharacter(characterId)
}

/**
 * Whether the "Reply" button may open the write screen. In-transit
 * letters stay unread until due but never block writing another
 * letter (daily cap is per account); only an undelivered AI reply
 * itself is not reply-able.
 */
fun canReplyToLetter(letter: LetterDto, thread: List<LetterDto>): Boolean {
    if (letter.direction != "ai") return false
    return letter.status != "in_transit"
}

/**
 * A short opening line that reads as a salutation ("Dear Xiaohui,",
 * "亲爱的晓辉：") gets the character's own hand; everything else
 * stays in the unified body serif. Presentation only — the text is
 * the letter's own first paragraph, nothing is added.
 */
fun isSalutationParagraph(paragraph: String): Boolean {
    val t = paragraph.trim()
    if (t.isEmpty() || t.length > 40) return false
    if (t.contains("。") || t.contains(". ")) return false
    return t.endsWith(":") || t.endsWith("：") || t.endsWith(",") ||
        t.endsWith("，") || t.startsWith("Dear ") || t.startsWith("亲爱的")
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
        val city = character?.displayCity?.takeIf { it.isNotBlank() }.orEmpty()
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
                                // P2 snapshot first; older letters
                                // fall back to city / system region.
                                place = localizedPlaceLabel(
                                    current.senderPlace
                                        ?.takeIf { it.isNotBlank() }
                                        ?: if (received) city
                                        else currentUserRegionLabel(),
                                    characterCity = if (received) city else null
                                ),
                                dateRaw = current.createdAt,
                                bottom = current.senderCountry
                                    ?: if (received) {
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
                                    style = if (index == 0 && received &&
                                        isSalutationParagraph(paragraph)
                                    ) {
                                        characterHandStyle(
                                            current.characterId, paragraph, sizeSp = 23
                                        )
                                    } else {
                                        LetterBodyStyle
                                    },
                                    color = MaterialTheme.colorScheme.onSurface
                                )
                            }
                        // Enclosed photo (P2): the print that
                        // travelled with this reply — white border,
                        // slight tilt, handwritten caption, AI label,
                        // tap to enlarge. No photo, no empty slot.
                        current.enclosedPhoto?.let { enclosed ->
                            Spacer(modifier = Modifier.height(PenpalSpacing.item))
                            EnclosedPhotoCard(
                                characterId = current.characterId,
                                photo = enclosed,
                                tilt = -1f,
                                modifier = Modifier
                                    .fillMaxWidth(0.78f)
                                    .align(Alignment.CenterHorizontally)
                            )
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
                            val signatureText = if (received) {
                                characterName
                            } else {
                                displayName?.takeIf { it.isNotBlank() }
                                    ?: stringResource(R.string.envelope_me)
                            }
                            Text(
                                text = signatureText,
                                style = if (received) {
                                    characterHandStyle(
                                        current.characterId, signatureText, sizeSp = 24
                                    )
                                } else {
                                    userHandStyle(signatureText, sizeSp = 24)
                                },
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
                            deliveryStageText(current, characterName, city).takeIf { it.isNotBlank() }?.let { stage ->
                                Text(
                                    text = stage,
                                    style = MaterialTheme.typography.bodyMedium,
                                    color = MaterialTheme.colorScheme.primary
                                )
                                Spacer(modifier = Modifier.height(6.dp))
                            }
                            InTransitRoute(
                                fromLabel = localizedPlaceLabel(
                                    current.senderPlace
                                        ?.takeIf { it.isNotBlank() }
                                        ?: currentUserRegionLabel()
                                ),
                                toLabel = localizedPlaceLabel(
                                    current.recipientPlace
                                        ?.takeIf { it.isNotBlank() } ?: city,
                                    characterCity = city
                                ),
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
                            deliveryStageText(current, characterName, city).takeIf { it.isNotBlank() }?.let { stage ->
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
            if (!received && current.status == "in_transit"
                && current.expeditedAt == null) {
                var confirmExpedite by remember(current.id) {
                    mutableStateOf(false) }
                OutlinedButton(
                    onClick = { confirmExpedite = true },
                    modifier = Modifier.fillMaxWidth().height(48.dp)
                ) {
                    Text(text = stringResource(R.string.letter_expedite))
                }
                Text(
                    text = stringResource(R.string.letter_expedite_hint),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
                if (confirmExpedite) {
                    AlertDialog(
                        onDismissRequest = { confirmExpedite = false },
                        title = { Text(stringResource(
                            R.string.letter_expedite)) },
                        text = { Text(stringResource(
                            R.string.letter_expedite_confirm)) },
                        confirmButton = {
                            TextButton(onClick = {
                                confirmExpedite = false
                                viewModel.expedite()
                            }) { Text(stringResource(
                                R.string.letter_expedite)) }
                        },
                        dismissButton = {
                            TextButton(onClick = {
                                confirmExpedite = false }) {
                                Text(stringResource(
                                    R.string.common_cancel)) }
                        }
                    )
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
                // Reply opens the write screen; in-transit letters
                // never block writing within the daily caps.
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
                                    R.string.letter_reply_waiting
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
