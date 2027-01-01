package com.junze.penpal.ui.home

import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Close
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Button
import androidx.compose.material3.FilterChip
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Text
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
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.junze.penpal.R
import com.junze.penpal.data.api.CharacterDto
import com.junze.penpal.data.api.LetterDto
import com.junze.penpal.data.prefs.SettingsStore
import com.junze.penpal.data.repository.PenpalRepository
import com.junze.penpal.ui.components.EmptyEnvelopeArt
import com.junze.penpal.ui.components.EnvelopeCard
import com.junze.penpal.ui.components.PostmarkLabel
import com.junze.penpal.ui.components.expectedArrivalText
import com.junze.penpal.ui.components.formatDateShanghai
import com.junze.penpal.ui.components.isInTransit
import com.junze.penpal.ui.components.PaperCard
import com.junze.penpal.ui.letters.displayCity
import com.junze.penpal.ui.components.Notice
import com.junze.penpal.ui.components.SessionExpiredException
import com.junze.penpal.ui.components.formatDateTimeShanghai
import com.junze.penpal.ui.components.userNotice
import com.junze.penpal.ui.theme.PenpalSpacing
import retrofit2.HttpException
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.Job
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import java.io.IOException

/**
 * Everything [HomeViewModel] needs from the data layer, behind an
 * interface so refresh/retry/cancellation wiring is unit-testable
 * with a fake (HomeViewModelTest) — the concrete repository needs
 * Room/Retrofit/DataStore and cannot be faked directly.
 */
internal interface HomeDataSource {
    val characters: Flow<List<CharacterDto>>
    val letters: Flow<List<LetterDto>>
    val drafts: Flow<Map<String, String>>
    val accountEmail: Flow<String?>
    val emailVerified: Flow<Boolean>
    val verifyBannerDismissedFor: Flow<String?>
    val displayName: Flow<String?>
    suspend fun saveVerifyBannerDismissedFor(email: String)
    suspend fun dailyLogin(): Result<Unit>
    suspend fun refreshPoints(): Result<Unit>
    suspend fun refreshCharacters(): Result<Unit>
    suspend fun refreshLetters(): Result<Unit>
    suspend fun processDue(): Result<Unit>
}

private class RepositoryHomeDataSource(
    private val repository: PenpalRepository,
    private val settings: SettingsStore
) : HomeDataSource {
    override val characters get() = repository.characters
    override val letters get() = repository.letters
    override val drafts get() = settings.allDrafts
    override val accountEmail get() = settings.accountEmail
    override val emailVerified get() = settings.emailVerified
    override val verifyBannerDismissedFor get() = settings.verifyBannerDismissedFor
    override val displayName get() = settings.displayName
    override suspend fun saveVerifyBannerDismissedFor(email: String) =
        settings.saveVerifyBannerDismissedFor(email)
    override suspend fun dailyLogin() = repository.dailyLogin().map { }
    override suspend fun refreshPoints() = repository.refreshPoints().map { }
    override suspend fun refreshCharacters() = repository.refreshCharacters()
    override suspend fun refreshLetters() = repository.refreshLetters()
    override suspend fun processDue() = repository.processDue().map { }
}

class HomeViewModel internal constructor(
    private val data: HomeDataSource
) : ViewModel() {

    constructor(repository: PenpalRepository, settings: SettingsStore) :
        this(RepositoryHomeDataSource(repository, settings))

    val characters: StateFlow<List<CharacterDto>> = data.characters
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), emptyList())

    val letters: StateFlow<List<LetterDto>> = data.letters
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), emptyList())

    /** Unsent drafts (characterId -> text) for 未发出的信. */
    val drafts: StateFlow<Map<String, String>> = data.drafts
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), emptyMap())

    /** Null = no email account yet; non-null + unverified = show the banner. */
    val accountEmail: StateFlow<String?> = data.accountEmail
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), null)

    val emailVerified: StateFlow<Boolean> = data.emailVerified
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), false)

    /** Email whose unverified banner was dismissed (P2, persisted). */
    val verifyBannerDismissedFor: StateFlow<String?> =
        data.verifyBannerDismissedFor
            .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), null)

    fun dismissVerifyBanner(email: String) {
        viewModelScope.launch {
            data.saveVerifyBannerDismissedFor(email)
        }
    }

    /** Virtual-world name written on received envelopes as addressee. */
    val displayName: StateFlow<String?> = data.displayName
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), null)

    private val _isRefreshing = MutableStateFlow(false)
    val isRefreshing: StateFlow<Boolean> = _isRefreshing

    // Points are no longer shown in the mailbox (P0: the balance
    // lives in the Me-page stamp album); refresh() still refreshes
    // the shared GET /points balance so that page is current.

    private val _notice = MutableStateFlow<Notice?>(null)
    val notice: StateFlow<Notice?> = _notice

    /**
     * Last letters-refresh failure, kept (not just a transient snackbar).
     * While set AND the timeline is empty, the screen shows an explicit
     * error card with retry — it must never silently show "还没有信"
     * when the server could not be reached or the session expired.
     * Cleared on the next refresh attempt / success.
     */
    private val _lettersError = MutableStateFlow<Notice?>(null)
    val lettersError: StateFlow<Notice?> = _lettersError

    /** True when the letters error is a dead session (sign in again). */
    private val _lettersErrorSessionExpired = MutableStateFlow(false)
    val lettersErrorSessionExpired: StateFlow<Boolean> = _lettersErrorSessionExpired

    // No init refresh: MainScaffold refreshes whenever the user navigates
    // back to HOME (so a letter discovered by a failed send — e.g. the
    // 409 unanswered-letter case — appears as soon as they return).
    private var backgroundRetryJob: Job? = null
    private var refreshJob: Job? = null
    private var refreshGeneration = 0

    fun refresh() {
        // Cancel BOTH the pending background retry and any in-flight
        // refresh, so manual refresh can never run concurrently with
        // (or be overwritten by) an earlier one.
        backgroundRetryJob?.cancel()
        refreshJob?.cancel()
        refreshJob = refreshInternal(backgroundAttempt = 0)
    }

    private fun refreshInternal(backgroundAttempt: Int): Job {
        val generation = ++refreshGeneration
        return viewModelScope.launch {
            if (generation != refreshGeneration) return@launch
            _isRefreshing.value = true
            // A new attempt supersedes the previous "retrying" copy:
            // never leave it on screen while this round runs (and a
            // success below must not resurrect it). Other one-off
            // notices (e.g. "Signed in") are left alone.
            clearRetryingNotice()
            _lettersError.value = null
            _lettersErrorSessionExpired.value = false
            // Device auth happens inside withAuth; the daily-login point
            // is best effort and never blocks the letter flow. Its
            // returned balance is NOT displayed (Bug 2): the only
            // displayed balance is GET /points via refreshPoints()
            // below, shared with the 我的 page.
            data.dailyLogin()
            if (!currentCoroutineContext().isActive) return@launch
            // App-side fallback for due replies (Bug 1): the backend
            // runs no scheduler, so without this trigger a due reply
            // is never generated. Once per refresh, only for registered
            // accounts (anonymous browsing has no letters), throttled
            // to at most one call per minute across rapid tab switches,
            // and fully silent on failure — it must never block the
            // timeline or pop an error. Runs BEFORE refreshLetters so
            // a reply generated here shows up in this same refresh.
            // Never called from letter-detail screens.
            triggerProcessDue()
            if (!currentCoroutineContext().isActive) return@launch
            data.refreshPoints()
            if (!currentCoroutineContext().isActive) return@launch
            var transportFailure = false
            var transportErrorNotice: Notice? = null
            data.refreshCharacters().onFailure {
                if (it.isTransportFailure()) {
                    transportFailure = true
                    transportErrorNotice = it.userNotice()
                }
                if (generation == refreshGeneration) _notice.value = it.userNotice()
            }
            if (!currentCoroutineContext().isActive) return@launch
            data.refreshLetters()
                .onSuccess {
                    if (generation == refreshGeneration) {
                        _lettersError.value = null
                        _lettersErrorSessionExpired.value = false
                    }
                }
                .onFailure {
                    if (it.isTransportFailure()) {
                        transportFailure = true
                        transportErrorNotice = it.userNotice()
                    }
                    if (generation == refreshGeneration) {
                        _lettersError.value = it.userNotice()
                        _lettersErrorSessionExpired.value = it is SessionExpiredException ||
                            (it is HttpException && it.code() == 401)
                        if (_notice.value == null) _notice.value = it.userNotice()
                    }
                }
            if (!currentCoroutineContext().isActive ||
                generation != refreshGeneration) return@launch
            _isRefreshing.value = false
            // Fault tolerance: a transport failure (lossy mobile link)
            // is not a dead end — cached characters/letters stay on
            // screen and we retry quietly in the background twice
            // (5s, then 15s) instead of leaving a one-shot error.
            // Manual refresh cancels the pending retry above.
            if (shouldScheduleBackgroundRetry(
                    transportFailure, backgroundAttempt, generation, refreshGeneration)) {
                // Dedicated "retrying" copy ONLY here, where a retry is
                // actually scheduled; the global unreachable wording
                // stays neutral for surfaces that do not retry.
                val retrying = Notice(R.string.home_network_retrying)
                if (_lettersError.value != null) _lettersError.value = retrying
                _notice.value = retrying
                backgroundRetryJob = viewModelScope.launch {
                    delay(BACKGROUND_RETRY_DELAYS_MS[backgroundAttempt])
                    refreshJob = refreshInternal(backgroundAttempt + 1)
                }
            } else if (transportFailure) {
                // Retry budget exhausted: replace any stale
                // "retrying" copy with the actual error — nothing
                // is retrying any more.
                if (_notice.value == Notice(R.string.home_network_retrying)) {
                    _notice.value = transportErrorNotice
                }
                if (_lettersError.value == Notice(R.string.home_network_retrying)) {
                    _lettersError.value = transportErrorNotice
                }
            } else {
                // Success (or a non-transport outcome already
                // surfaced above): the retrying copy is stale.
                clearRetryingNotice()
            }
        }
    }

    /**
     * Best-effort process-due trigger (Bug 1), called only from
     * [refresh] — i.e. at most once per Home open / pull-to-refresh,
     * never from letter-detail screens. Skipped for anonymous browsers
     * (no letters to reply to) and throttled to one call per minute so
     * rapid tab switching cannot spam the endpoint. All failures are
     * swallowed: the backend scheduler (when it lands) is the real
     * fix; this is only a fallback, and a failed trigger must never
     * surface as an error or block the timeline.
     */
    private var lastProcessDueAtMs = 0L

    private suspend fun triggerProcessDue() {
        if (data.accountEmail.first() == null) return
        val now = System.currentTimeMillis()
        if (now - lastProcessDueAtMs < PROCESS_DUE_MIN_INTERVAL_MS) return
        lastProcessDueAtMs = now
        runCatching { data.processDue() }
    }

    /** Drop the dedicated retrying notice if it is showing. */
    private fun clearRetryingNotice() {
        if (_notice.value == Notice(R.string.home_network_retrying)) {
            _notice.value = null
        }
        if (_lettersError.value == Notice(R.string.home_network_retrying)) {
            _lettersError.value = null
        }
    }

    fun clearNotice() {
        _notice.value = null
    }

    /**
     * One-off notice to show on Home (e.g. "Signed in" after a login
     * that navigates away from the Account screen). Home's snackbar
     * consumes and clears it, so it never repeats on a later visit.
     */
    fun showNotice(notice: Notice) {
        _notice.value = notice
    }

    companion object {
        /** Min gap between App-side process-due triggers (see above). */
        const val PROCESS_DUE_MIN_INTERVAL_MS = 60_000L

        /** Quiet background retries after a transport failure. */
        val BACKGROUND_RETRY_DELAYS_MS = listOf(5_000L, 15_000L)
    }
}

/** Transport-class failure worth a quiet background retry: IO errors
 * and transient gateway statuses (502/503/504, tunnel reconnecting).
 * Applies to BOTH characters and letters refresh. */
internal fun Throwable.isTransportFailure(): Boolean =
    this is IOException ||
        (this is HttpException && code() in setOf(502, 503, 504))

/** Pure scheduling decision, unit-tested: only the latest generation,
 * only on transport failure, only below the attempt cap. */
internal fun shouldScheduleBackgroundRetry(
    transportFailure: Boolean,
    backgroundAttempt: Int,
    generation: Int,
    currentGeneration: Int,
    maxAttempts: Int = HomeViewModel.BACKGROUND_RETRY_DELAYS_MS.size
): Boolean = transportFailure &&
    backgroundAttempt < maxAttempts &&
    generation == currentGeneration

/** Read-time line for one timeline row (Asia/Shanghai, never invented). */
@Composable
fun letterReadLine(letter: LetterDto): String {
    return if (letter.direction == "ai") {
        val readAt = letter.userReadAt ?: letter.readAt
        if (readAt.isNullOrBlank()) stringResource(R.string.letter_read_mine_unread)
        else stringResource(R.string.letter_read_mine, formatDateTimeShanghai(readAt))
    } else {
        val readAt = letter.characterReadAt
        when {
            !readAt.isNullOrBlank() ->
                stringResource(R.string.letter_read_theirs, formatDateTimeShanghai(readAt))
            // Stage already says "has read your letter and is writing
            // back" (replying/delivered are time-derived; the exact
            // character_read_at is only stamped when the reply is
            // claimed). The meta line must not contradict it with
            // "not read yet" — say read, without inventing a time.
            letter.deliveryStage == "replying" ||
                letter.deliveryStage == "delivered" ->
                stringResource(R.string.letter_read_theirs_read)
            else -> stringResource(R.string.letter_read_theirs_notyet)
        }
    }
}

/** Mailbox filter (P0, user decision #12: in the first version). */
private enum class MailboxFilter { ALL, RECEIVED, SENT, UNSENT }

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun HomeScreen(
    viewModel: HomeViewModel,
    onLetterClick: (Int) -> Unit,
    onVerifyClick: () -> Unit,
    onRefreshUnread: () -> Unit = {},
    onLoginClick: () -> Unit = {},
    onGoPenPals: () -> Unit = {},
    onDraftClick: (String) -> Unit = {}
) {
    val characters by viewModel.characters.collectAsState()
    val letters by viewModel.letters.collectAsState()
    val drafts by viewModel.drafts.collectAsState()
    val accountEmail by viewModel.accountEmail.collectAsState()
    val emailVerified by viewModel.emailVerified.collectAsState()
    val verifyBannerDismissedFor by viewModel.verifyBannerDismissedFor
        .collectAsState()
    val displayName by viewModel.displayName.collectAsState()
    val isRefreshing by viewModel.isRefreshing.collectAsState()
    val notice by viewModel.notice.collectAsState()
    val lettersError by viewModel.lettersError.collectAsState()
    val lettersErrorSessionExpired by viewModel.lettersErrorSessionExpired.collectAsState()

    val snackbarHostState = remember { SnackbarHostState() }
    val noticeText = notice?.let { stringResource(it.resId, *it.args.toTypedArray()) }
    LaunchedEffect(noticeText) {
        noticeText?.let {
            snackbarHostState.showSnackbar(it)
            viewModel.clearNotice()
        }
    }

    // Unverified users are never blocked — just a gentle tag, and
    // dismissible for good (per account; verification stays on the
    // account page).
    val showVerifyBanner = accountEmail != null && !emailVerified &&
        verifyBannerDismissedFor != accountEmail
    val characterById = characters.associateBy { it.id }
    var filter by remember { mutableStateOf(MailboxFilter.ALL) }

    // In-transit (my letter out, reply not back) is pinned on top and
    // never duplicated in the list below. The filter applies to both
    // sections: in-transit letters are sent letters.
    val inTransit = letters.filter { isInTransit(it) }
    val rest = letters.filter { !isInTransit(it) }
    val shownInTransit = if (filter == MailboxFilter.RECEIVED ||
        filter == MailboxFilter.UNSENT
    ) {
        emptyList()
    } else {
        inTransit
    }
    val shownRest = when (filter) {
        MailboxFilter.ALL -> rest
        MailboxFilter.RECEIVED -> rest.filter { it.direction == "ai" }
        MailboxFilter.SENT -> rest.filter { it.direction != "ai" }
        MailboxFilter.UNSENT -> emptyList()
    }
    val todayLine = remember {
        val today = java.time.LocalDate.now(com.junze.penpal.ui.components.SHANGHAI_ZONE)
        val locale = java.util.Locale.getDefault()
        val pattern = if (locale.language == "en") "EEEE, MMM d" else "M月d日 · EEEE"
        today.format(java.time.format.DateTimeFormatter.ofPattern(pattern, locale))
    }

    Scaffold(
        snackbarHost = { SnackbarHost(snackbarHostState) },
        topBar = {
            TopAppBar(
                title = {
                    Column {
                        Text(
                            text = stringResource(R.string.app_name),
                            style = MaterialTheme.typography.labelLarge,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                        Text(
                            text = todayLine,
                            style = MaterialTheme.typography.titleLarge
                        )
                    }
                },
                actions = {
                    IconButton(onClick = {
                        viewModel.refresh()
                        onRefreshUnread()
                    }) {
                        Icon(
                            Icons.Filled.Refresh,
                            contentDescription = stringResource(R.string.action_refresh_desc)
                        )
                    }
                }
            )
        }
    ) { padding ->
        LazyColumn(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
                .padding(horizontal = PenpalSpacing.page),
            verticalArrangement = Arrangement.spacedBy(PenpalSpacing.item)
        ) {
            // The epigraph only greets an empty mailbox now; once
            // letters exist it would just be noise on every open.
            if (letters.isEmpty() && drafts.isEmpty() && lettersError == null && !isRefreshing) {
                item {
                    Column {
                        Text(
                            text = stringResource(R.string.home_subtitle),
                            style = MaterialTheme.typography.headlineMedium,
                            modifier = Modifier.padding(
                                top = PenpalSpacing.item,
                                bottom = PenpalSpacing.item
                            )
                        )
                        HorizontalDivider(
                            color = MaterialTheme.colorScheme.outlineVariant
                        )
                    }
                }
            }
            if (showVerifyBanner) {
                item {
                    PaperCard(
                        containerColor = MaterialTheme.colorScheme.primaryContainer
                    ) {
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .padding(PenpalSpacing.card),
                            horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            Column(modifier = Modifier.weight(1f)) {
                                PostmarkLabel(text = stringResource(R.string.verify_tag))
                                Spacer(modifier = Modifier.height(6.dp))
                                Text(
                                    text = stringResource(R.string.verify_banner),
                                    style = MaterialTheme.typography.bodyMedium
                                )
                            }
                            OutlinedButton(onClick = onVerifyClick) {
                                Text(text = stringResource(R.string.verify_action))
                            }
                            IconButton(onClick = {
                                accountEmail?.let {
                                    viewModel.dismissVerifyBanner(it)
                                }
                            }) {
                                Icon(
                                    Icons.Filled.Close,
                                    contentDescription = stringResource(
                                        R.string.verify_banner_dismiss
                                    )
                                )
                            }
                        }
                    }
                }
            }
            // Filter: 全部 / 收到 / 寄出 (first version, decision #12).
            if (letters.isNotEmpty() || drafts.isNotEmpty()) {
                item {
                    Row(
                        modifier = Modifier.horizontalScroll(
                            rememberScrollState()
                        ),
                        horizontalArrangement = Arrangement.spacedBy(8.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        FilterChip(
                            selected = filter == MailboxFilter.ALL,
                            onClick = { filter = MailboxFilter.ALL },
                            label = { Text(text = stringResource(R.string.mailbox_filter_all)) }
                        )
                        FilterChip(
                            selected = filter == MailboxFilter.RECEIVED,
                            onClick = { filter = MailboxFilter.RECEIVED },
                            label = { Text(text = stringResource(R.string.mailbox_filter_received)) }
                        )
                        FilterChip(
                            selected = filter == MailboxFilter.SENT,
                            onClick = { filter = MailboxFilter.SENT },
                            label = { Text(text = stringResource(R.string.mailbox_filter_sent)) }
                        )
                        FilterChip(
                            selected = filter == MailboxFilter.UNSENT,
                            onClick = { filter = MailboxFilter.UNSENT },
                            label = {
                                Text(
                                    text = stringResource(
                                        R.string.mailbox_filter_unsent
                                    )
                                )
                            }
                        )
                        if (isRefreshing) CircularProgressIndicator()
                    }
                }
            }
            // Empty timeline: error card when the refresh failed (never
            // a silent "信箱还是空的"), blank-envelope empty state only
            // when the refresh succeeded and the mailbox is empty.
            if (letters.isEmpty() && drafts.isEmpty() && !isRefreshing) {
                val error = lettersError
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
                                Spacer(modifier = Modifier.height(12.dp))
                                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                    Button(
                                        onClick = {
                                            viewModel.refresh()
                                            onRefreshUnread()
                                        }
                                    ) {
                                        Text(text = stringResource(R.string.action_retry))
                                    }
                                    if (lettersErrorSessionExpired) {
                                        OutlinedButton(onClick = onLoginClick) {
                                            Text(text = stringResource(R.string.account_login_register))
                                        }
                                    }
                                }
                            }
                        }
                    }
                } else {
                    item {
                        Column(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalAlignment = Alignment.CenterHorizontally
                        ) {
                            Spacer(modifier = Modifier.height(PenpalSpacing.section))
                            EmptyEnvelopeArt()
                            Spacer(modifier = Modifier.height(PenpalSpacing.item))
                            Text(
                                text = stringResource(R.string.home_no_letters),
                                style = MaterialTheme.typography.bodyLarge
                            )
                            Spacer(modifier = Modifier.height(PenpalSpacing.item))
                            Button(onClick = onGoPenPals) {
                                Text(text = stringResource(R.string.mailbox_go_penpals))
                            }
                        }
                    }
                }
            }
            if (shownInTransit.isNotEmpty()) {
                item {
                    Text(
                        text = stringResource(R.string.mailbox_in_transit),
                        style = MaterialTheme.typography.titleLarge
                    )
                }
                items(shownInTransit, key = { "t-${it.id}" }) { letter ->
                    EnvelopeRow(
                        letter = letter,
                        character = characterById[letter.characterId],
                        displayName = displayName,
                        onClick = { onLetterClick(letter.id) }
                    )
                }
            }
            if (filter == MailboxFilter.UNSENT) {
                if (drafts.isEmpty()) {
                    item {
                        Text(
                            text = stringResource(R.string.mailbox_unsent_empty),
                            style = MaterialTheme.typography.bodyMedium,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }
                }
                items(drafts.entries.toList(), key = { "draft-${it.key}" }) { (cid, text) ->
                    PaperCard(
                        containerColor = MaterialTheme.colorScheme.surface
                    ) {
                        Column(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clickable { onDraftClick(cid) }
                                .padding(PenpalSpacing.card)
                        ) {
                            Text(
                                text = stringResource(
                                    R.string.mailbox_unsent_to,
                                    characterById[cid]?.name ?: cid
                                ),
                                style = MaterialTheme.typography.titleMedium
                            )
                            Spacer(modifier = Modifier.height(4.dp))
                            Text(
                                text = text.take(80),
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                                maxLines = 2
                            )
                            Spacer(modifier = Modifier.height(4.dp))
                            Text(
                                text = stringResource(
                                    R.string.mailbox_unsent_continue
                                ),
                                style = MaterialTheme.typography.bodySmall,
                                color = MaterialTheme.colorScheme.primary
                            )
                        }
                    }
                }
            }
            if (letters.isNotEmpty() && filter != MailboxFilter.UNSENT &&
                shownInTransit.isEmpty() && shownRest.isEmpty()
            ) {
                item {
                    Text(
                        text = stringResource(R.string.mailbox_filter_empty),
                        style = MaterialTheme.typography.bodyMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                }
            }
            items(shownRest, key = { it.id }) { letter ->
                EnvelopeRow(
                    letter = letter,
                    character = characterById[letter.characterId],
                    displayName = displayName,
                    onClick = { onLetterClick(letter.id) }
                )
            }
            item { Spacer(modifier = Modifier.height(16.dp)) }
        }
    }
}

/** One envelope plus its printed metadata line (date, read state,
 * expected arrival date only — never a countdown, never a preview). */
@Composable
private fun EnvelopeRow(
    letter: LetterDto,
    character: CharacterDto?,
    displayName: String?,
    onClick: () -> Unit
) {
    val name = character?.name ?: stringResource(R.string.home_friend_fallback)
    val arrival = expectedArrivalText(letter.expectedReplyAt, letter.replyDueAt)
    val meta = listOfNotNull(
        if (letter.direction == "ai") {
            stringResource(R.string.home_letter_received, name)
        } else {
            stringResource(R.string.home_letter_sent, name)
        },
        formatDateShanghai(letter.createdAt).takeIf { it.isNotBlank() },
        letterReadLine(letter),
        arrival.takeIf { it.isNotBlank() && isInTransit(letter) }
    ).joinToString(" · ")
    EnvelopeCard(
        letter = letter,
        characterName = name,
        characterCity = character?.displayCity,
        userDisplayName = displayName,
        metaLine = meta,
        onClick = onClick
    )
}
