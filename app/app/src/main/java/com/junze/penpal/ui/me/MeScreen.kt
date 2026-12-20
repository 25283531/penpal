package com.junze.penpal.ui.me

import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.KeyboardArrowRight
import androidx.compose.material3.Button
import androidx.compose.material3.Divider
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.RadioButton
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
import androidx.compose.ui.draw.clip
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.junze.penpal.R
import com.junze.penpal.data.api.ActivityDto
import com.junze.penpal.data.api.EntitlementDto
import com.junze.penpal.data.api.MembershipStatusDto
import com.junze.penpal.data.api.MessageDto
import com.junze.penpal.data.api.UnlocksDto
import com.junze.penpal.data.prefs.SettingsStore
import com.junze.penpal.data.repository.PenpalRepository
import com.junze.penpal.ui.components.LocaleHelper
import com.junze.penpal.ui.components.PaperCard
import com.junze.penpal.ui.components.PaperSectionTitle
import com.junze.penpal.ui.components.formatDateTimeShanghai
import com.junze.penpal.ui.theme.PenpalSpacing
import com.junze.penpal.ui.components.Notice
import com.junze.penpal.ui.components.isValidDisplayName
import com.junze.penpal.ui.components.userNotice
import com.junze.penpal.ui.update.AppUpdateViewModel
import com.junze.penpal.ui.update.UpdateUiState
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.launch

class MeViewModel(
    private val repository: PenpalRepository,
    settings: SettingsStore
) : ViewModel() {

    /** Null = no email account on this device. */
    val accountEmail: StateFlow<String?> = settings.accountEmail
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), null)

    val emailVerified: StateFlow<Boolean> = settings.emailVerified
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), false)

    /** Virtual-world name (the name pen pals call the user by). */
    val displayName: StateFlow<String?> = settings.displayName
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), null)

    /** App language ("zh" default, "en"); drives the language switch UI. */
    val language: StateFlow<String> = settings.language
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), LocaleHelper.LANGUAGE_ZH)

    private val _membership = MutableStateFlow<MembershipStatusDto?>(null)
    val membership: StateFlow<MembershipStatusDto?> = _membership

    /** Subscription entitlement from GET /billing/entitlement — the
     * source of truth for the current tier once Play Billing is live.
     * Null until loaded / on failure: the card then falls back to the
     * membership-status plan and never invents a paid tier. */
    private val _entitlement = MutableStateFlow<EntitlementDto?>(null)
    val entitlement: StateFlow<EntitlementDto?> = _entitlement

    /**
     * Points: the ONE shared balance (Bug 2) — [PenpalRepository.pointsState],
     * written only by GET /points, the same flow Home reads. Null means
     * "not loaded yet", never 0: the UI shows loading / load-failed,
     * never a fake 0 (the old code rendered a failed load as 0 via
     * `points?.points ?: 0`). A failed refresh keeps the last good
     * value and surfaces [pointsError].
     */
    val points: StateFlow<Int?> = repository.pointsState.points

    /** Last points-refresh failure as a localised notice (null = none). */
    val pointsError: StateFlow<Notice?> = repository.pointsState.error
        .map { it?.userNotice() }
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), null)

    private val _unlocks = MutableStateFlow<UnlocksDto?>(null)
    val unlocks: StateFlow<UnlocksDto?> = _unlocks

    private val _messages = MutableStateFlow<List<MessageDto>>(emptyList())
    val messages: StateFlow<List<MessageDto>> = _messages

    private val _activities = MutableStateFlow<List<ActivityDto>>(emptyList())
    val activities: StateFlow<List<ActivityDto>> = _activities

    private val _notice = MutableStateFlow<Notice?>(null)
    val notice: StateFlow<Notice?> = _notice

    private val _busy = MutableStateFlow(false)
    val busy: StateFlow<Boolean> = _busy

    init {
        refresh()
    }

    /** Fetch-on-open: membership / points / unlocks / messages / activities.
     * Also syncs the virtual-world name from the server (GET /auth/me) so
     * the page never shows a stale name; that sync is best effort. */
    fun refresh() {
        viewModelScope.launch {
            repository.getProfile()
            repository.getMembershipStatus().onSuccess { _membership.value = it }
            repository.getEntitlement().onSuccess { _entitlement.value = it }
            repository.refreshPoints()
            repository.getUnlocks().onSuccess { _unlocks.value = it }
            repository.getMessages()
                .onSuccess { _messages.value = it }
                .onFailure { _notice.value = it.userNotice() }
            repository.getActivities().onSuccess { _activities.value = it }
        }
    }

    /** Rename the virtual-world name. Validated the same way as at
     * registration; the server applies it immediately and the local copy
     * follows the response. */
    fun updateDisplayName(name: String) {
        val trimmed = name.trim()
        if (!isValidDisplayName(trimmed)) {
            _notice.value = Notice(R.string.err_invalid_display_name)
            return
        }
        viewModelScope.launch {
            _busy.value = true
            repository.updateDisplayName(trimmed)
                .onSuccess { _notice.value = Notice(R.string.account_display_name_saved) }
                .onFailure { _notice.value = it.userNotice() }
            _busy.value = false
        }
    }

    fun logout() {
        viewModelScope.launch {
            _busy.value = true
            repository.logout()
                .onSuccess { _notice.value = Notice(R.string.account_logged_out) }
                .onFailure { _notice.value = it.userNotice() }
            _busy.value = false
        }
    }

    fun clearNotice() {
        _notice.value = null
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun MeScreen(
    viewModel: MeViewModel,
    updateViewModel: AppUpdateViewModel,
    onAccountClick: () -> Unit,
    onPrivacyClick: () -> Unit,
    onSubscriptionClick: () -> Unit = {},
    onMemoryClick: () -> Unit = {},
    onLanguageChange: (String) -> Unit = {}
) {
    val membership by viewModel.membership.collectAsState()
    val entitlement by viewModel.entitlement.collectAsState()
    val points by viewModel.points.collectAsState()
    val pointsError by viewModel.pointsError.collectAsState()
    val unlocks by viewModel.unlocks.collectAsState()
    val messages by viewModel.messages.collectAsState()
    val activities by viewModel.activities.collectAsState()
    val notice by viewModel.notice.collectAsState()
    val busy by viewModel.busy.collectAsState()
    val accountEmail by viewModel.accountEmail.collectAsState()
    val emailVerified by viewModel.emailVerified.collectAsState()
    val displayName by viewModel.displayName.collectAsState()
    val language by viewModel.language.collectAsState()

    val snackbarHostState = remember { SnackbarHostState() }
    val noticeText = notice?.let { stringResource(it.resId, *it.args.toTypedArray()) }
    LaunchedEffect(noticeText) {
        noticeText?.let {
            snackbarHostState.showSnackbar(it)
            viewModel.clearNotice()
        }
    }

    // Manual update check answers through the same snackbar ("already
    // the latest" / check failed / download / verify / install
    // failures). The update dialog itself is rendered at scaffold
    // level, so this page only needs the message.
    val updateState by updateViewModel.state.collectAsState()
    val updateMessage by updateViewModel.manualMessage.collectAsState()
    val updateMessageText = updateMessage?.let {
        stringResource(it.resId, *it.args.toTypedArray())
    }
    LaunchedEffect(updateMessageText) {
        updateMessageText?.let {
            snackbarHostState.showSnackbar(it)
            updateViewModel.clearManualMessage()
        }
    }

    var editingName by remember { mutableStateOf(false) }
    var nameDraft by remember { mutableStateOf("") }

    Scaffold(
        snackbarHost = { SnackbarHost(snackbarHostState) },
        topBar = { TopAppBar(title = { Text(text = stringResource(R.string.nav_me)) }) }
    ) { padding ->
        LazyColumn(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
                .padding(horizontal = PenpalSpacing.page),
            verticalArrangement = Arrangement.spacedBy(PenpalSpacing.item)
        ) {
            item { Spacer(modifier = Modifier.height(4.dp)) }

            // ---- Profile header: avatar initial + virtual-world name
            // (editable, applies immediately) + email + verified chip.
            // Paper card; the avatar carries a postmark-style ring.
            item {
                PaperCard(
                    containerColor = MaterialTheme.colorScheme.primaryContainer
                ) {
                    Column(modifier = Modifier.padding(PenpalSpacing.card)) {
                        Row(
                            horizontalArrangement = Arrangement.spacedBy(16.dp),
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            // Postmark ring: cinnabar outline on paper,
                            // ink initial — a stamp, not a filled disc.
                            Box(
                                modifier = Modifier
                                    .size(64.dp)
                                    .clip(CircleShape)
                                    .background(MaterialTheme.colorScheme.surface)
                                    .border(
                                        2.dp,
                                        MaterialTheme.colorScheme.primary,
                                        CircleShape
                                    ),
                                contentAlignment = Alignment.Center
                            ) {
                                Text(
                                    text = (displayName ?: accountEmail)
                                        ?.firstOrNull()?.toString() ?: "？",
                                    style = MaterialTheme.typography.headlineMedium,
                                    color = MaterialTheme.colorScheme.primary
                                )
                            }
                            Column(modifier = Modifier.weight(1f)) {
                                if (editingName) {
                                    OutlinedTextField(
                                        value = nameDraft,
                                        onValueChange = { nameDraft = it.take(20) },
                                        label = { Text(text = stringResource(R.string.account_display_name)) },
                                        modifier = Modifier.fillMaxWidth(),
                                        singleLine = true,
                                        isError = nameDraft.isNotBlank() &&
                                            !isValidDisplayName(nameDraft.trim())
                                    )
                                    Spacer(modifier = Modifier.height(8.dp))
                                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                        Button(
                                            onClick = {
                                                viewModel.updateDisplayName(nameDraft)
                                                editingName = false
                                            },
                                            enabled = !busy && isValidDisplayName(nameDraft.trim())
                                        ) { Text(text = stringResource(R.string.common_save)) }
                                        OutlinedButton(onClick = { editingName = false }) {
                                            Text(text = stringResource(R.string.common_cancel))
                                        }
                                    }
                                } else {
                                    Text(
                                        text = displayName
                                            ?: stringResource(R.string.account_display_name_not_set),
                                        style = MaterialTheme.typography.titleLarge
                                    )
                                    Spacer(modifier = Modifier.height(4.dp))
                                    Text(
                                        text = accountEmail
                                            ?: stringResource(R.string.account_not_logged_in_short),
                                        style = MaterialTheme.typography.bodyMedium,
                                        color = MaterialTheme.colorScheme.onSurfaceVariant
                                    )
                                    if (emailVerified) {
                                        Spacer(modifier = Modifier.height(4.dp))
                                        Text(
                                            text = "✓ " + stringResource(R.string.me_verified),
                                            style = MaterialTheme.typography.bodyMedium,
                                            color = MaterialTheme.colorScheme.primary,
                                            fontWeight = FontWeight.Medium
                                        )
                                    }
                                }
                            }
                            if (accountEmail != null && !editingName) {
                                TextButton(onClick = {
                                    nameDraft = displayName ?: ""
                                    editingName = true
                                }) {
                                    Text(text = stringResource(R.string.common_edit))
                                }
                            }
                        }
                        if (accountEmail != null) {
                            Spacer(modifier = Modifier.height(12.dp))
                            Text(
                                text = stringResource(R.string.account_display_name_hint),
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                        } else {
                            Spacer(modifier = Modifier.height(12.dp))
                            Button(
                                onClick = onAccountClick,
                                modifier = Modifier.fillMaxWidth().height(48.dp)
                            ) {
                                Text(text = stringResource(R.string.account_login_register))
                            }
                        }
                    }
                }
            }

            // ---- Membership / subscription ----
            // Current tier comes from GET /billing/entitlement when it
            // loaded, else the membership-status plan. The entry row
            // opens the subscription page (Play Billing).
            item {
                PaperCard(
                    modifier = Modifier.fillMaxWidth(),
                    containerColor = MaterialTheme.colorScheme.primaryContainer
                ) {
                    Column(modifier = Modifier.padding(PenpalSpacing.card)) {
                        Text(
                            text = stringResource(R.string.me_membership),
                            style = MaterialTheme.typography.titleMedium
                        )
                        Spacer(modifier = Modifier.height(4.dp))
                        Text(
                            text = membershipText(entitlement?.plan ?: membership?.plan),
                            style = MaterialTheme.typography.bodyLarge,
                            fontWeight = FontWeight.Medium
                        )
                        entitlement?.expiresAt?.takeIf { it.isNotBlank() }?.let { expiresAt ->
                            Text(
                                text = stringResource(
                                    R.string.sub_expires_at,
                                    formatDateTimeShanghai(expiresAt)
                                ),
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                        }
                        Text(
                            text = stringResource(R.string.me_membership_plan),
                            style = MaterialTheme.typography.bodyMedium,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                        Spacer(modifier = Modifier.height(PenpalSpacing.tight))
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clickable(onClick = onSubscriptionClick)
                                .padding(vertical = 8.dp),
                            horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            Column(modifier = Modifier.weight(1f)) {
                                Text(
                                    text = stringResource(R.string.me_subscription_entry),
                                    style = MaterialTheme.typography.bodyLarge,
                                    fontWeight = FontWeight.Medium
                                )
                                Text(
                                    text = stringResource(R.string.me_subscription_hint),
                                    style = MaterialTheme.typography.bodyMedium,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant
                                )
                            }
                            Icon(
                                Icons.AutoMirrored.Filled.KeyboardArrowRight,
                                contentDescription = null,
                                tint = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                        }
                    }
                }
            }

            // ---- Memory management (B4) ----
            // What each pen pal remembers: view per pen pal, delete
            // single memories, or stop all memory use for them.
            item {
                PaperCard(
                    modifier = Modifier.fillMaxWidth(),
                    containerColor = MaterialTheme.colorScheme.surface
                ) {
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .clickable(onClick = onMemoryClick)
                            .padding(PenpalSpacing.card),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Column(modifier = Modifier.weight(1f)) {
                            Text(
                                text = stringResource(R.string.me_memory_entry),
                                style = MaterialTheme.typography.bodyLarge,
                                fontWeight = FontWeight.Medium
                            )
                            Text(
                                text = stringResource(R.string.me_memory_hint),
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                        }
                        Icon(
                            Icons.AutoMirrored.Filled.KeyboardArrowRight,
                            contentDescription = null,
                            tint = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }
                }
            }

            // ---- Points / unlocks ----
            // Bug 2: a failed load must NEVER render as 0. Null means
            // "not loaded yet": show loading, or the load error with a
            // retry, until GET /points succeeds. The value itself comes
            // from the shared balance Home reads too, so the two pages
            // always agree.
            item {
                PaperCard(
                    containerColor = MaterialTheme.colorScheme.surface
                ) {
                    Column(modifier = Modifier.padding(PenpalSpacing.card)) {
                        Text(
                            text = stringResource(R.string.me_points),
                            style = MaterialTheme.typography.titleMedium
                        )
                        Spacer(modifier = Modifier.height(4.dp))
                        val currentPoints = points
                        if (currentPoints != null) {
                            Text(
                                text = stringResource(R.string.me_points_current, currentPoints),
                                style = MaterialTheme.typography.bodyLarge,
                                fontWeight = FontWeight.Medium
                            )
                            Spacer(modifier = Modifier.height(8.dp))
                            // Progress to the next points unlock (thresholds
                            // from the server when available, else 100 / 300).
                            val thresholds = unlocks?.thresholds?.get("points")
                                ?.filter { it > 0 }?.sorted()?.takeIf { it.isNotEmpty() }
                                ?: listOf(100, 300)
                            val nextThreshold = thresholds.firstOrNull { it > currentPoints }
                            LinearProgressIndicator(
                                progress = if (nextThreshold != null) {
                                    currentPoints.toFloat() / nextThreshold
                                } else {
                                    1f
                                },
                                modifier = Modifier.fillMaxWidth()
                            )
                            Spacer(modifier = Modifier.height(4.dp))
                            Text(
                                text = if (nextThreshold != null) {
                                    stringResource(
                                        R.string.me_points_next_unlock,
                                        nextThreshold - currentPoints
                                    )
                                } else {
                                    stringResource(R.string.me_points_all_unlocked)
                                },
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.primary
                            )
                        } else if (pointsError != null) {
                            Text(
                                text = stringResource(
                                    pointsError!!.resId,
                                    *pointsError!!.args.toTypedArray()
                                ),
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                            Spacer(modifier = Modifier.height(8.dp))
                            OutlinedButton(onClick = { viewModel.refresh() }) {
                                Text(text = stringResource(R.string.action_retry))
                            }
                        } else {
                            Text(
                                text = stringResource(R.string.me_points_loading),
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                        }
                        Spacer(modifier = Modifier.height(4.dp))
                        Text(
                            text = stringResource(R.string.me_points_hint),
                            style = MaterialTheme.typography.bodyMedium,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                        val unlocked = unlocks?.unlockedCharacterIds
                        if (!unlocked.isNullOrEmpty()) {
                            Spacer(modifier = Modifier.height(8.dp))
                            Text(
                                text = stringResource(
                                    R.string.me_unlocks_line,
                                    unlocked.size,
                                    unlocked.joinToString(
                                        if (language == LocaleHelper.LANGUAGE_EN) ", " else "、"
                                    )
                                ),
                                style = MaterialTheme.typography.bodyMedium
                            )
                        }
                    }
                }
            }

            // ---- Account ----
            item {
                PaperCard(
                    containerColor = MaterialTheme.colorScheme.surface
                ) {
                    Column(modifier = Modifier.padding(PenpalSpacing.card)) {
                        Text(
                            text = stringResource(R.string.account_title),
                            style = MaterialTheme.typography.titleMedium
                        )
                        Spacer(modifier = Modifier.height(8.dp))
                        Text(
                            text = accountEmail ?: stringResource(R.string.account_not_logged_in_short),
                            style = MaterialTheme.typography.titleMedium,
                            fontWeight = FontWeight.Medium
                        )
                        Spacer(modifier = Modifier.height(4.dp))
                        Text(
                            text = when {
                                accountEmail == null -> stringResource(R.string.account_not_logged_in)
                                emailVerified -> stringResource(R.string.account_verified)
                                else -> stringResource(R.string.account_unverified)
                            },
                            style = MaterialTheme.typography.bodyMedium,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                        Spacer(modifier = Modifier.height(8.dp))
                        // Entry row to the account page, where the
                        // password / verify forms live. Only the row that
                        // applies to this account state is shown — never
                        // the forms themselves (they used to be embedded
                        // here, so opening "我" read as opening the
                        // change-password page).
                        if (accountEmail != null) {
                            Row(
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .clickable(onClick = onAccountClick)
                                    .padding(vertical = 8.dp),
                                horizontalArrangement = Arrangement.SpaceBetween,
                                verticalAlignment = Alignment.CenterVertically
                            ) {
                                Text(
                                    text = stringResource(
                                        if (emailVerified) {
                                            R.string.account_change_password
                                        } else {
                                            R.string.account_verify_email
                                        }
                                    ),
                                    style = MaterialTheme.typography.bodyLarge,
                                    fontWeight = FontWeight.Medium
                                )
                                Icon(
                                    Icons.AutoMirrored.Filled.KeyboardArrowRight,
                                    contentDescription = null,
                                    tint = MaterialTheme.colorScheme.onSurfaceVariant
                                )
                            }
                            Spacer(modifier = Modifier.height(8.dp))
                        }
                        if (accountEmail != null) {
                            OutlinedButton(
                                onClick = { viewModel.logout() },
                                enabled = !busy,
                                modifier = Modifier.fillMaxWidth().height(48.dp)
                            ) {
                                Text(text = stringResource(R.string.account_logout))
                            }
                        } else {
                            Button(
                                onClick = onAccountClick,
                                modifier = Modifier.fillMaxWidth().height(48.dp)
                            ) {
                                Text(text = stringResource(R.string.account_login_register))
                            }
                        }
                    }
                }
            }

            // ---- Language: Chinese (default) / English. Takes effect
            // immediately — the Activity is recreated (not the app) and
            // the choice is persisted, so it survives a force-stop. ----
            item {
                PaperCard(
                    containerColor = MaterialTheme.colorScheme.surface
                ) {
                    Column(modifier = Modifier.padding(PenpalSpacing.card)) {
                        Text(
                            text = stringResource(R.string.me_language_title),
                            style = MaterialTheme.typography.titleMedium
                        )
                        Spacer(modifier = Modifier.height(8.dp))
                        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                            // Language names are shown in their own language
                            // (standard practice) in both locales.
                            LanguageOption(
                                label = "中文",
                                selected = language != LocaleHelper.LANGUAGE_EN,
                                onClick = { onLanguageChange(LocaleHelper.LANGUAGE_ZH) },
                                modifier = Modifier.weight(1f)
                            )
                            LanguageOption(
                                label = "English",
                                selected = language == LocaleHelper.LANGUAGE_EN,
                                onClick = { onLanguageChange(LocaleHelper.LANGUAGE_EN) },
                                modifier = Modifier.weight(1f)
                            )
                        }
                    }
                }
            }

            // NOTE: the change-password form and the verify-email entry
            // used to be embedded here, so opening "我" read as opening
            // the change-password page. They live only on the account
            // page now (AccountScreen); this page links there through
            // the "修改密码" / "验证邮箱" row in the account card above.

            // ---- Messages & activities (fetch-on-open) ----
            item {
                PaperSectionTitle(text = stringResource(R.string.messages))
            }
            if (messages.isEmpty() && activities.isEmpty()) {
                item {
                    Text(
                        text = stringResource(R.string.messages_empty),
                        style = MaterialTheme.typography.bodyMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                }
            }
            items(activities, key = { "a-${it.id}" }) { activity ->
                MessageRow(
                    title = activity.title,
                    content = activity.text(),
                    tag = stringResource(R.string.me_tag_activity)
                )
            }
            items(messages, key = { "m-${it.id}" }) { message ->
                MessageRow(
                    title = message.title,
                    content = message.text(),
                    tag = stringResource(R.string.me_tag_message)
                )
            }

            // ---- About ----
            item {
                Divider()
                // The app icon itself, so the "我" page shows the new
                // postman artwork too (same foreground as the launcher).
                Image(
                    painter = painterResource(R.drawable.ic_launcher_foreground),
                    contentDescription = stringResource(R.string.me_icon_desc),
                    modifier = Modifier
                        .size(72.dp)
                        .clip(RoundedCornerShape(16.dp))
                )
                Spacer(modifier = Modifier.height(8.dp))
                Text(
                    text = stringResource(R.string.about_title),
                    style = MaterialTheme.typography.titleLarge
                )
                Text(
                    text = stringResource(R.string.about_text),
                    style = MaterialTheme.typography.bodyMedium,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
                Text(
                    text = stringResource(R.string.version),
                    style = MaterialTheme.typography.bodyMedium,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
                Spacer(modifier = Modifier.height(8.dp))
                // Manual update check: one tap, one check, always an
                // answer (snackbar, or the update dialog). While a
                // check / download is running the row is disabled.
                val updateBusy = updateState is UpdateUiState.Checking ||
                    updateState is UpdateUiState.Downloading
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clickable(enabled = !updateBusy) {
                            updateViewModel.checkManual()
                        }
                        .padding(vertical = 8.dp),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Text(
                        text = if (updateBusy) {
                            stringResource(R.string.update_checking)
                        } else {
                            stringResource(R.string.update_check)
                        },
                        style = MaterialTheme.typography.bodyLarge,
                        fontWeight = FontWeight.Medium
                    )
                    Icon(
                        Icons.AutoMirrored.Filled.KeyboardArrowRight,
                        contentDescription = null,
                        tint = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                }
                Spacer(modifier = Modifier.height(8.dp))
                OutlinedButton(onClick = onPrivacyClick) {
                    Text(text = stringResource(R.string.privacy_policy))
                }
                Spacer(modifier = Modifier.height(16.dp))
            }
        }
    }
}

/** One row of the language switch: radio + the language's own name. */
@Composable
private fun LanguageOption(
    label: String,
    selected: Boolean,
    onClick: () -> Unit,
    modifier: Modifier = Modifier
) {
    Row(
        modifier = modifier
            .clickable(onClick = onClick)
            .padding(vertical = 4.dp),
        verticalAlignment = androidx.compose.ui.Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(4.dp)
    ) {
        RadioButton(selected = selected, onClick = onClick)
        Text(text = label, style = MaterialTheme.typography.bodyLarge)
    }
}

@Composable
private fun membershipText(plan: String?): String {
    return when (plan) {
        "member" -> stringResource(R.string.me_plan_member)
        "premium" -> stringResource(R.string.me_plan_premium)
        else -> stringResource(R.string.me_membership_free)
    }
}

@Composable
private fun MessageRow(title: String, content: String, tag: String) {
    PaperCard(
        containerColor = MaterialTheme.colorScheme.surface
    ) {
        Column(modifier = Modifier.padding(PenpalSpacing.card)) {
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Text(
                    text = tag,
                    style = MaterialTheme.typography.labelLarge,
                    color = MaterialTheme.colorScheme.primary
                )
                Text(text = title, fontWeight = FontWeight.Medium)
            }
            Spacer(modifier = Modifier.height(4.dp))
            Text(
                text = content,
                style = MaterialTheme.typography.bodyMedium,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )
        }
    }
}
