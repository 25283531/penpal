package com.junze.penpal.ui.me

import android.content.Intent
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
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.KeyboardArrowRight
import androidx.compose.material3.AlertDialog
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
import androidx.compose.material3.Switch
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
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.draw.clip
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.junze.penpal.R
import com.junze.penpal.data.api.EntitlementDto
import com.junze.penpal.data.api.InviteDto
import com.junze.penpal.data.api.MembershipStatusDto
import com.junze.penpal.data.api.ProfileDto
import com.junze.penpal.data.api.UnlocksDto
import com.junze.penpal.data.prefs.SettingsStore
import com.junze.penpal.data.repository.PenpalRepository
import com.junze.penpal.ui.components.LocaleHelper
import com.junze.penpal.ui.components.PaperCard
import com.junze.penpal.ui.components.Stamp
import com.junze.penpal.ui.components.formatDateTimeShanghai
import com.junze.penpal.ui.theme.PenpalSpacing
import com.junze.penpal.ui.components.Notice
import com.junze.penpal.ui.components.isValidDisplayName
import com.junze.penpal.ui.components.userNotice
import com.junze.penpal.ui.update.SelfUpdateHandle
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.launch

class MeViewModel(
    private val repository: PenpalRepository,
    private val settings: SettingsStore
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

    /** Per-character handwriting on/off (P1 §7 accessibility fallback). */
    val characterFontsEnabled: StateFlow<Boolean> = settings.characterFontsEnabled
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), true)

    fun setCharacterFontsEnabled(enabled: Boolean) {
        viewModelScope.launch { settings.saveCharacterFontsEnabled(enabled) }
    }

    /** Reduce motion: posting animation becomes a short fade. */
    val reduceMotion: StateFlow<Boolean> = settings.reduceMotion
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), false)

    fun setReduceMotion(enabled: Boolean) {
        viewModelScope.launch { settings.saveReduceMotion(enabled) }
    }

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

    private val _invite = MutableStateFlow<InviteDto?>(null)
    val invite: StateFlow<InviteDto?> = _invite

    /** Server profile incl. postmark region (P2). */
    private val _profile = MutableStateFlow<ProfileDto?>(null)
    val profile: StateFlow<ProfileDto?> = _profile


    private val _notice = MutableStateFlow<Notice?>(null)
    val notice: StateFlow<Notice?> = _notice

    private val _busy = MutableStateFlow(false)
    val busy: StateFlow<Boolean> = _busy

    init {
        refresh()
    }

    /** Fetch-on-open: membership / points / unlocks.
     * Also syncs the virtual-world name from the server (GET /auth/me) so
     * the page never shows a stale name; that sync is best effort. */
    fun refresh() {
        viewModelScope.launch {
            repository.getProfile().onSuccess { _profile.value = it }
            repository.getMembershipStatus().onSuccess { _membership.value = it }
            repository.getEntitlement().onSuccess { _entitlement.value = it }
            repository.refreshPoints()
            repository.getUnlocks().onSuccess { _unlocks.value = it }
            repository.getInvite().onSuccess { _invite.value = it }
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

    /** Save the postmark region (country + province/state only). */
    fun updateRegion(country: String, state: String) {
        viewModelScope.launch {
            _busy.value = true
            repository.updateRegion(
                country.trim().uppercase().takeIf { it.isNotBlank() },
                state.trim().takeIf { it.isNotBlank() }
            ).onSuccess {
                _profile.value = it
                _notice.value = Notice(R.string.me_region_saved)
            }.onFailure { _notice.value = it.userNotice() }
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

    /** Permanently delete the account (Play batch B). The repository
     * clears the local session only after the server confirms, so a
     * failure here leaves the user signed in with data intact. */
    fun deleteAccount(password: String) {
        viewModelScope.launch {
            _busy.value = true
            repository.deleteAccount(password)
                .onSuccess { _notice.value = Notice(R.string.account_deleted) }
                .onFailure { _notice.value = it.userNotice() }
            _busy.value = false
        }
    }

    /** Redeem a friend's invite code (before first letter). */
    fun redeemInvite(code: String) {
        if (code.isBlank()) return
        viewModelScope.launch {
            _busy.value = true
            repository.redeemInvite(code)
                .onSuccess { _notice.value = Notice(R.string.me_invite_redeemed) }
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
    selfUpdate: SelfUpdateHandle,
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
    val invite by viewModel.invite.collectAsState()
    val notice by viewModel.notice.collectAsState()
    val busy by viewModel.busy.collectAsState()
    val accountEmail by viewModel.accountEmail.collectAsState()
    val emailVerified by viewModel.emailVerified.collectAsState()
    val displayName by viewModel.displayName.collectAsState()
    val language by viewModel.language.collectAsState()
    val characterFontsEnabled by viewModel.characterFontsEnabled.collectAsState()
    val reduceMotion by viewModel.reduceMotion.collectAsState()
    val profile by viewModel.profile.collectAsState()

    val snackbarHostState = remember { SnackbarHostState() }
    val noticeText = notice?.let { stringResource(it.resId, *it.args.toTypedArray()) }
    LaunchedEffect(noticeText) {
        noticeText?.let {
            snackbarHostState.showSnackbar(it)
            viewModel.clearNotice()
        }
    }

    val updateMessage by selfUpdate.manualMessage.collectAsState()
    val updateMessageText = updateMessage?.let {
        stringResource(it.resId, *it.args.toTypedArray())
    }
    LaunchedEffect(updateMessageText) {
        updateMessageText?.let {
            snackbarHostState.showSnackbar(it)
            selfUpdate.clearManualMessage()
        }
    }

    var editingName by remember { mutableStateOf(false) }
    var nameDraft by remember { mutableStateOf("") }
    var showDeleteAccount by remember { mutableStateOf(false) }
    var deletePassword by remember { mutableStateOf("") }
    var editingRegion by remember { mutableStateOf(false) }
    var regionCountryDraft by remember { mutableStateOf("") }
    var regionStateDraft by remember { mutableStateOf("") }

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

            // ---- Profile: postmark-ring initial + virtual-world name
            // (editable) + email + verified mark. ----
            item {
                PaperCard(
                    containerColor = MaterialTheme.colorScheme.primaryContainer
                ) {
                    Column(modifier = Modifier.padding(PenpalSpacing.card)) {
                        Row(
                            horizontalArrangement = Arrangement.spacedBy(16.dp),
                            verticalAlignment = Alignment.CenterVertically
                        ) {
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

            // ---- Stamp album: membership + points + unlock progress
            // in ONE card (they were three). A failed points load must
            // NEVER render as 0: null = not loaded yet. ----
            item {
                PaperCard(
                    modifier = Modifier.fillMaxWidth(),
                    containerColor = MaterialTheme.colorScheme.surface
                ) {
                    Column(modifier = Modifier.padding(PenpalSpacing.card)) {
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.Top
                        ) {
                            Column(modifier = Modifier.weight(1f)) {
                                Text(
                                    text = stringResource(R.string.me_stamp_album),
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
                                    text = stringResource(membershipBenefitsRes(entitlement?.plan ?: membership?.plan)),
                                    style = MaterialTheme.typography.bodyMedium,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant
                                )
                            }
                            Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                                Stamp(characterId = "US01", width = 34.dp, height = 42.dp)
                                Stamp(characterId = "UK01", width = 34.dp, height = 42.dp)
                                Stamp(characterId = "AI01", width = 34.dp, height = 42.dp)
                            }
                        }
                        Spacer(modifier = Modifier.height(PenpalSpacing.tight))
                        Divider(color = MaterialTheme.colorScheme.outlineVariant)
                        Spacer(modifier = Modifier.height(PenpalSpacing.tight))
                        val currentPoints = points
                        if (currentPoints != null) {
                            Text(
                                text = stringResource(R.string.me_points_current, currentPoints),
                                style = MaterialTheme.typography.bodyLarge,
                                fontWeight = FontWeight.Medium
                            )
                            Spacer(modifier = Modifier.height(8.dp))
                            val thresholds = unlocks?.thresholds?.get("points")
                                ?.filter { it > 0 }?.sorted()?.takeIf { it.isNotEmpty() }
                                ?: listOf(
                                    100, 300, 400, 500, 600, 700, 800, 900,
                                    1000, 1100, 1200, 1300, 1400, 1500, 1600
                                )
                            val plan = entitlement?.plan ?: membership?.plan
                            val nextThreshold = pointsNextThreshold(currentPoints, thresholds)
                            if (plan == "premium") {
                                // Premium already opens every past-issue
                                // pen pal: a points-progress bar would
                                // imply something is still locked.
                                Text(
                                    text = stringResource(R.string.me_points_premium_all_open),
                                    style = MaterialTheme.typography.bodyMedium,
                                    color = MaterialTheme.colorScheme.primary
                                )
                            } else {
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
                            }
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
                        Spacer(modifier = Modifier.height(PenpalSpacing.tight))
                        EntryRow(
                            title = stringResource(R.string.me_subscription_entry),
                            subtitle = stringResource(R.string.me_subscription_hint),
                            onClick = onSubscriptionClick
                        )
                        // ---- Invite channel: my code/link to share,
                        // and redeem a friend's code. Invites grant
                        // archive-unlock milestones, not points. ----
                        Spacer(modifier = Modifier.height(PenpalSpacing.tight))
                        Divider(color = MaterialTheme.colorScheme.outlineVariant)
                        Spacer(modifier = Modifier.height(PenpalSpacing.tight))
                        Text(
                            text = stringResource(R.string.me_invite_title),
                            style = MaterialTheme.typography.titleMedium
                        )
                        Spacer(modifier = Modifier.height(4.dp))
                        Text(
                            text = stringResource(R.string.me_invite_hint),
                            style = MaterialTheme.typography.bodyMedium,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                        val inviteCode = invite?.code
                        if (inviteCode != null) {
                            Spacer(modifier = Modifier.height(8.dp))
                            Text(
                                text = stringResource(R.string.me_invite_my_code, inviteCode),
                                style = MaterialTheme.typography.bodyLarge,
                                fontWeight = FontWeight.Medium
                            )
                            invite?.referralCount?.let { count ->
                                Text(
                                    text = stringResource(R.string.me_invite_count, count),
                                    style = MaterialTheme.typography.bodyMedium,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant
                                )
                            }
                            Spacer(modifier = Modifier.height(8.dp))
                            val context = LocalContext.current
                            val shareText = stringResource(
                                R.string.me_invite_share_text,
                                inviteCode, invite?.link ?: ""
                            )
                            OutlinedButton(onClick = {
                                val intent = Intent(Intent.ACTION_SEND).apply {
                                    type = "text/plain"
                                    putExtra(Intent.EXTRA_TEXT, shareText)
                                }
                                context.startActivity(
                                    Intent.createChooser(intent, null))
                            }) {
                                Text(text = stringResource(R.string.me_invite_share))
                            }
                        }
                        Spacer(modifier = Modifier.height(8.dp))
                        var redeemDraft by remember { mutableStateOf("") }
                        Row(
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            OutlinedTextField(
                                value = redeemDraft,
                                onValueChange = { redeemDraft = it },
                                label = { Text(stringResource(R.string.me_invite_redeem_label)) },
                                singleLine = true,
                                modifier = Modifier.weight(1f)
                            )
                            Button(
                                onClick = { viewModel.redeemInvite(redeemDraft) },
                                enabled = !busy && redeemDraft.isNotBlank()
                            ) { Text(text = stringResource(R.string.me_invite_redeem)) }
                        }
                    }
                }
            }

            // ---- Entries as one list: memory / account / language /
            // update (direct flavor only) / privacy. (The old 消息 section is gone: it
            // duplicated the mailbox's unread + in-transit state.) ----
            item {
                PaperCard(
                    modifier = Modifier.fillMaxWidth(),
                    containerColor = MaterialTheme.colorScheme.surface
                ) {
                    Column(
                        modifier = Modifier.padding(
                            horizontal = PenpalSpacing.card,
                            vertical = PenpalSpacing.tight
                        )
                    ) {
                        EntryRow(
                            title = stringResource(R.string.me_memory_entry),
                            subtitle = stringResource(R.string.me_memory_hint),
                            onClick = onMemoryClick
                        )
                        Divider(color = MaterialTheme.colorScheme.outlineVariant)
                        EntryRow(
                            title = stringResource(R.string.account_title),
                            subtitle = when {
                                accountEmail == null ->
                                    stringResource(R.string.account_not_logged_in_short)
                                emailVerified -> stringResource(R.string.account_verified)
                                else -> stringResource(R.string.account_unverified)
                            },
                            onClick = onAccountClick
                        )
                        Divider(color = MaterialTheme.colorScheme.outlineVariant)
                        Column(modifier = Modifier.padding(vertical = 8.dp)) {
                            Text(
                                text = stringResource(R.string.me_language_title),
                                style = MaterialTheme.typography.bodyLarge,
                                fontWeight = FontWeight.Medium
                            )
                            Spacer(modifier = Modifier.height(4.dp))
                            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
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
                        Divider(color = MaterialTheme.colorScheme.outlineVariant)
                        SwitchRow(
                            title = stringResource(R.string.me_character_fonts),
                            subtitle = stringResource(R.string.me_character_fonts_hint),
                            checked = characterFontsEnabled,
                            onCheckedChange = { viewModel.setCharacterFontsEnabled(it) }
                        )
                        Divider(color = MaterialTheme.colorScheme.outlineVariant)
                        SwitchRow(
                            title = stringResource(R.string.me_reduce_motion),
                            subtitle = stringResource(R.string.me_reduce_motion_hint),
                            checked = reduceMotion,
                            onCheckedChange = { viewModel.setReduceMotion(it) }
                        )
                        Divider(color = MaterialTheme.colorScheme.outlineVariant)
                        // Postmark region (P2): country + province/
                        // state only, stamped on sent envelopes.
                        Column(modifier = Modifier.padding(vertical = 8.dp)) {
                            Text(
                                text = stringResource(R.string.me_region_title),
                                style = MaterialTheme.typography.bodyLarge,
                                fontWeight = FontWeight.Medium
                            )
                            Spacer(modifier = Modifier.height(4.dp))
                            val regionText = listOfNotNull(
                                profile?.regionState?.takeIf { it.isNotBlank() },
                                profile?.regionCountry?.takeIf { it.isNotBlank() }
                            ).joinToString(" · ")
                            Text(
                                text = if (regionText.isNotBlank()) {
                                    stringResource(
                                        R.string.me_region_current, regionText
                                    )
                                } else {
                                    stringResource(R.string.me_region_unset)
                                },
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                            Text(
                                text = stringResource(R.string.me_region_hint),
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                            if (accountEmail != null) {
                                Spacer(modifier = Modifier.height(8.dp))
                                if (editingRegion) {
                                    OutlinedTextField(
                                        value = regionCountryDraft,
                                        onValueChange = {
                                            regionCountryDraft =
                                                it.filter { c -> c.isLetter() }
                                                    .take(2).uppercase()
                                        },
                                        label = {
                                            Text(
                                                text = stringResource(
                                                    R.string.me_region_country
                                                )
                                            )
                                        },
                                        modifier = Modifier.fillMaxWidth(),
                                        singleLine = true
                                    )
                                    Spacer(modifier = Modifier.height(8.dp))
                                    OutlinedTextField(
                                        value = regionStateDraft,
                                        onValueChange = {
                                            regionStateDraft = it.take(64)
                                        },
                                        label = {
                                            Text(
                                                text = stringResource(
                                                    R.string.me_region_state
                                                )
                                            )
                                        },
                                        modifier = Modifier.fillMaxWidth(),
                                        singleLine = true
                                    )
                                    Spacer(modifier = Modifier.height(8.dp))
                                    Row(
                                        horizontalArrangement =
                                            Arrangement.spacedBy(8.dp)
                                    ) {
                                        Button(
                                            onClick = {
                                                viewModel.updateRegion(
                                                    regionCountryDraft,
                                                    regionStateDraft
                                                )
                                                editingRegion = false
                                            },
                                            enabled = !busy
                                        ) {
                                            Text(
                                                text = stringResource(
                                                    R.string.common_save
                                                )
                                            )
                                        }
                                        OutlinedButton(
                                            onClick = { editingRegion = false }
                                        ) {
                                            Text(
                                                text = stringResource(
                                                    R.string.common_cancel
                                                )
                                            )
                                        }
                                    }
                                } else {
                                    OutlinedButton(onClick = {
                                        regionCountryDraft =
                                            profile?.regionCountry ?: ""
                                        regionStateDraft =
                                            profile?.regionState ?: ""
                                        editingRegion = true
                                    }) {
                                        Text(
                                            text = stringResource(
                                                R.string.common_edit
                                            )
                                        )
                                    }
                                }
                            }
                        }
                        // Self-update entry: direct flavor only. In
                        // the play flavor there is no entry at all
                        // (Play owns updates) — not a disabled one.
                        if (selfUpdate.enabled) {
                            Divider(color = MaterialTheme.colorScheme.outlineVariant)
                            val updateBusy = selfUpdate.isBusy()
                            EntryRow(
                                title = if (updateBusy) {
                                    stringResource(R.string.update_checking)
                                } else {
                                    stringResource(R.string.update_check)
                                },
                                subtitle = stringResource(R.string.version),
                                enabled = !updateBusy,
                                onClick = { selfUpdate.checkManual() }
                            )
                        }
                        Divider(color = MaterialTheme.colorScheme.outlineVariant)
                        EntryRow(
                            title = stringResource(R.string.privacy_policy),
                            subtitle = null,
                            onClick = onPrivacyClick
                        )
                        if (accountEmail != null) {
                            Spacer(modifier = Modifier.height(8.dp))
                            OutlinedButton(
                                onClick = { viewModel.logout() },
                                enabled = !busy,
                                modifier = Modifier.fillMaxWidth().height(48.dp)
                            ) {
                                Text(text = stringResource(R.string.account_logout))
                            }
                            Spacer(modifier = Modifier.height(8.dp))
                            OutlinedButton(
                                onClick = {
                                    deletePassword = ""
                                    showDeleteAccount = true
                                },
                                enabled = !busy,
                                modifier = Modifier.fillMaxWidth().height(48.dp)
                            ) {
                                Text(
                                    text = stringResource(R.string.account_delete),
                                    color = MaterialTheme.colorScheme.error
                                )
                            }
                            Spacer(modifier = Modifier.height(8.dp))
                        }
                    }
                }
            }

            // ---- Footer: small logo + about + version. The logo's
            // home is here, not mid-page at 72dp. ----
            item {
                Column(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalAlignment = Alignment.CenterHorizontally
                ) {
                    Spacer(modifier = Modifier.height(PenpalSpacing.tight))
                    Image(
                        painter = painterResource(R.drawable.ic_launcher_foreground),
                        contentDescription = stringResource(R.string.me_icon_desc),
                        modifier = Modifier
                            .size(36.dp)
                            .clip(RoundedCornerShape(8.dp))
                    )
                    Spacer(modifier = Modifier.height(6.dp))
                    Text(
                        text = stringResource(R.string.app_name),
                        style = MaterialTheme.typography.titleSmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                    Spacer(modifier = Modifier.height(4.dp))
                    Text(
                        text = stringResource(R.string.about_text),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                    Spacer(modifier = Modifier.height(4.dp))
                    Text(
                        text = stringResource(R.string.font_licenses),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                    Spacer(modifier = Modifier.height(4.dp))
                    Text(
                        text = stringResource(R.string.version),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                    Spacer(modifier = Modifier.height(16.dp))
                }
            }
        }
    }

    if (showDeleteAccount) {
        AlertDialog(
            onDismissRequest = { if (!busy) showDeleteAccount = false },
            title = { Text(text = stringResource(R.string.account_delete)) },
            text = {
                Column {
                    Text(text = stringResource(R.string.account_delete_warning))
                    Spacer(modifier = Modifier.height(12.dp))
                    OutlinedTextField(
                        value = deletePassword,
                        onValueChange = { deletePassword = it },
                        label = {
                            Text(text = stringResource(R.string.account_current_password))
                        },
                        singleLine = true,
                        visualTransformation = PasswordVisualTransformation(),
                        modifier = Modifier.fillMaxWidth()
                    )
                }
            },
            confirmButton = {
                TextButton(
                    onClick = {
                        showDeleteAccount = false
                        viewModel.deleteAccount(deletePassword)
                        deletePassword = ""
                    },
                    enabled = !busy && deletePassword.isNotEmpty()
                ) {
                    Text(
                        text = stringResource(R.string.account_delete_confirm),
                        color = MaterialTheme.colorScheme.error
                    )
                }
            },
            dismissButton = {
                TextButton(
                    onClick = { showDeleteAccount = false },
                    enabled = !busy
                ) {
                    Text(text = stringResource(R.string.common_cancel))
                }
            }
        )
    }
}

/** One settings switch row (title + hint + switch). */
@Composable
private fun SwitchRow(
    title: String,
    subtitle: String,
    checked: Boolean,
    onCheckedChange: (Boolean) -> Unit
) {
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .padding(vertical = 8.dp),
        horizontalArrangement = Arrangement.SpaceBetween,
        verticalAlignment = Alignment.CenterVertically
    ) {
        Column(modifier = Modifier.weight(1f)) {
            Text(
                text = title,
                style = MaterialTheme.typography.bodyLarge,
                fontWeight = FontWeight.Medium
            )
            Text(
                text = subtitle,
                style = MaterialTheme.typography.bodyMedium,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )
        }
        Switch(checked = checked, onCheckedChange = onCheckedChange)
    }
}

/** One tappable entry row in a list card. */
@Composable
private fun EntryRow(
    title: String,
    subtitle: String?,
    onClick: () -> Unit,
    enabled: Boolean = true
) {
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .clickable(enabled = enabled, onClick = onClick)
            .padding(vertical = 10.dp),
        horizontalArrangement = Arrangement.SpaceBetween,
        verticalAlignment = Alignment.CenterVertically
    ) {
        Column(modifier = Modifier.weight(1f)) {
            Text(
                text = title,
                style = MaterialTheme.typography.bodyLarge,
                fontWeight = FontWeight.Medium
            )
            if (subtitle != null) {
                Text(
                    text = subtitle,
                    style = MaterialTheme.typography.bodyMedium,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }
        }
        Icon(
            Icons.AutoMirrored.Filled.KeyboardArrowRight,
            contentDescription = null,
            tint = MaterialTheme.colorScheme.onSurfaceVariant
        )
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
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(4.dp)
    ) {
        RadioButton(selected = selected, onClick = onClick)
        Text(text = label, style = MaterialTheme.typography.bodyLarge)
    }
}

/** Next points threshold above [points], or null when every points
 * tier is reached. Premium opens the whole archive, so the points
 * progress line is replaced by an all-open note (see MeScreen). */
internal fun pointsNextThreshold(points: Int, thresholds: List<Int>): Int? =
    thresholds.filter { it > points }.minOrNull()

/** Benefits line under the plan name in the stamp album: must follow
 * the CURRENT tier (member/premium must not show free benefits). */
internal fun membershipBenefitsRes(plan: String?): Int = when (plan) {
    "member" -> R.string.me_membership_plan_member
    "premium" -> R.string.me_membership_plan_premium
    else -> R.string.me_membership_plan
}

@Composable
private fun membershipText(plan: String?): String {
    return when (plan) {
        "member" -> stringResource(R.string.me_plan_member)
        "premium" -> stringResource(R.string.me_plan_premium)
        else -> stringResource(R.string.me_membership_free)
    }
}
