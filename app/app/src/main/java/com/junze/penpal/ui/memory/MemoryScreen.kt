package com.junze.penpal.ui.memory

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Switch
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
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.junze.penpal.R
import com.junze.penpal.data.api.CharacterDto
import com.junze.penpal.data.api.MemoryDto
import com.junze.penpal.data.repository.PenpalRepository
import com.junze.penpal.ui.components.Notice
import com.junze.penpal.ui.components.PaperCard
import com.junze.penpal.ui.components.PostmarkLabel
import com.junze.penpal.ui.components.formatDateShanghai
import com.junze.penpal.ui.components.userNotice
import com.junze.penpal.ui.theme.PenpalSpacing
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.launch

/**
 * B4 memory management: what one pen pal remembers about the user,
 * straight from the backend (GET /api/v1/memories?character_id=...).
 * Memories are server truth only — never cached locally, never
 * invented: a failed load shows the error and a retry, a failed
 * delete / switch keeps the previous state on screen.
 */
class MemoryViewModel(
    private val repository: PenpalRepository
) : ViewModel() {

    /** Pen pals to pick from (Room cache, refreshed on open). */
    val characters: StateFlow<List<CharacterDto>> = repository.characters
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), emptyList())

    private val _selectedCharacterId = MutableStateFlow<String?>(null)
    val selectedCharacterId: StateFlow<String?> = _selectedCharacterId

    /** Null = not loaded (yet) for the selected pen pal. */
    private val _memories = MutableStateFlow<List<MemoryDto>?>(null)
    val memories: StateFlow<List<MemoryDto>?> = _memories

    /** The stop-all switch for the selected pen pal, as the backend
     * last confirmed it. */
    private val _disabledAll = MutableStateFlow(false)
    val disabledAll: StateFlow<Boolean> = _disabledAll

    private val _loading = MutableStateFlow(false)
    val loading: StateFlow<Boolean> = _loading

    /** A delete / switch write is in flight. */
    private val _busy = MutableStateFlow(false)
    val busy: StateFlow<Boolean> = _busy

    private val _notice = MutableStateFlow<Notice?>(null)
    val notice: StateFlow<Notice?> = _notice

    private var loadJob: Job? = null

    /** Bumped per load: a superseded load (pen pal switched, or a
     * retry) must not apply its result, error, or loading flag —
     * the repository turns cancellation into a failure Result, so
     * without this a quick switch would flash a spurious error. */
    private var loadGeneration = 0

    init {
        viewModelScope.launch { repository.refreshCharacters() }
        // Default to the first pen pal once the list lands, so the
        // page opens on real memories instead of an empty picker.
        viewModelScope.launch {
            characters.collect { list ->
                if (_selectedCharacterId.value == null) {
                    list.firstOrNull()?.let { selectCharacter(it.id) }
                }
            }
        }
    }

    fun selectCharacter(characterId: String) {
        if (_selectedCharacterId.value == characterId && _memories.value != null) return
        _selectedCharacterId.value = characterId
        load()
    }

    /** (Re)load the selected pen pal's memories + stop-all switch. */
    fun load() {
        val characterId = _selectedCharacterId.value ?: return
        loadJob?.cancel()
        val generation = ++loadGeneration
        loadJob = viewModelScope.launch {
            _loading.value = true
            _memories.value = null
            val result = repository.getMemories(characterId)
            if (generation != loadGeneration) return@launch
            result
                .onSuccess { response ->
                    _memories.value = response.memories
                    _disabledAll.value = response.disabledAll
                }
                .onFailure { _notice.value = it.userNotice() }
            _loading.value = false
        }
    }

    /** Delete one memory; it leaves the list only after the backend
     * confirms (DELETE /api/v1/memories/{id}). */
    fun deleteMemory(memory: MemoryDto) {
        if (_busy.value) return
        viewModelScope.launch {
            _busy.value = true
            repository.deleteMemory(memory.id)
                .onSuccess {
                    _memories.value = _memories.value?.filterNot { it.id == memory.id }
                    _notice.value = Notice(R.string.memory_deleted)
                }
                .onFailure { _notice.value = it.userNotice() }
            _busy.value = false
        }
    }

    /** Stop / resume all memory use for the selected pen pal
     * (PUT /api/v1/memories/settings). The switch follows the
     * backend's answer, never an optimistic guess. */
    fun setDisabledAll(disabledAll: Boolean) {
        val characterId = _selectedCharacterId.value ?: return
        if (_busy.value) return
        viewModelScope.launch {
            _busy.value = true
            repository.setMemoryDisabledAll(characterId, disabledAll)
                .onSuccess { response ->
                    if (_selectedCharacterId.value == characterId) {
                        _disabledAll.value = response.disabledAll
                    }
                    _notice.value = Notice(R.string.memory_settings_saved)
                }
                .onFailure { _notice.value = it.userNotice() }
            _busy.value = false
        }
    }

    fun clearNotice() {
        _notice.value = null
    }
}

/** Localised label for a backend memory kind. */
@Composable
private fun memoryKindLabel(kind: String?): String = stringResource(
    when (kind) {
        "milestone" -> R.string.memory_kind_milestone
        "progress" -> R.string.memory_kind_progress
        "emotion" -> R.string.memory_kind_emotion
        "insight" -> R.string.memory_kind_insight
        else -> R.string.memory_kind_note
    }
)

/**
 * Memory management page (from the Me tab): pick a pen pal, see what
 * they remember, delete single memories, or stop all memory use for
 * that pen pal. Letter-paper dress like the rest of the app —
 * PaperCards on the paper ground, postmark labels for state.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun MemoryScreen(
    viewModel: MemoryViewModel,
    onBack: () -> Unit
) {
    val characters by viewModel.characters.collectAsState()
    val selectedCharacterId by viewModel.selectedCharacterId.collectAsState()
    val memories by viewModel.memories.collectAsState()
    val disabledAll by viewModel.disabledAll.collectAsState()
    val loading by viewModel.loading.collectAsState()
    val busy by viewModel.busy.collectAsState()
    val notice by viewModel.notice.collectAsState()

    val snackbarHostState = remember { SnackbarHostState() }
    val noticeText = notice?.let { stringResource(it.resId, *it.args.toTypedArray()) }
    LaunchedEffect(noticeText) {
        noticeText?.let {
            snackbarHostState.showSnackbar(it)
            viewModel.clearNotice()
        }
    }

    var pendingDelete by remember { mutableStateOf<MemoryDto?>(null) }
    pendingDelete?.let { memory ->
        AlertDialog(
            onDismissRequest = { pendingDelete = null },
            title = { Text(text = stringResource(R.string.memory_delete_title)) },
            text = { Text(text = stringResource(R.string.memory_delete_body)) },
            confirmButton = {
                TextButton(
                    onClick = {
                        pendingDelete = null
                        viewModel.deleteMemory(memory)
                    },
                    enabled = !busy
                ) {
                    Text(text = stringResource(R.string.memory_delete))
                }
            },
            dismissButton = {
                TextButton(onClick = { pendingDelete = null }) {
                    Text(text = stringResource(R.string.common_cancel))
                }
            }
        )
    }

    Scaffold(
        snackbarHost = { SnackbarHost(snackbarHostState) },
        topBar = {
            TopAppBar(
                title = { Text(text = stringResource(R.string.memory_title)) },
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
        LazyColumn(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
                .padding(horizontal = PenpalSpacing.page),
            verticalArrangement = Arrangement.spacedBy(PenpalSpacing.item)
        ) {
            item { Spacer(modifier = Modifier.height(PenpalSpacing.tight)) }
            item {
                Text(
                    text = stringResource(R.string.memory_intro),
                    style = MaterialTheme.typography.bodyLarge,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }

            // ---- Pick a pen pal ----
            item {
                Text(
                    text = stringResource(R.string.memory_pick_character),
                    style = MaterialTheme.typography.titleMedium
                )
            }
            if (characters.isEmpty()) {
                item {
                    Text(
                        text = stringResource(R.string.memory_no_characters),
                        style = MaterialTheme.typography.bodyMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                }
            } else {
                item {
                    LazyRow(
                        horizontalArrangement = Arrangement.spacedBy(PenpalSpacing.tight)
                    ) {
                        items(characters, key = { it.id }) { character ->
                            if (character.id == selectedCharacterId) {
                                Button(onClick = { viewModel.selectCharacter(character.id) }) {
                                    Text(text = character.name)
                                }
                            } else {
                                OutlinedButton(
                                    onClick = { viewModel.selectCharacter(character.id) }
                                ) {
                                    Text(text = character.name)
                                }
                            }
                        }
                    }
                }
            }

            // ---- Stop-all switch for the selected pen pal ----
            if (selectedCharacterId != null) {
                item {
                    PaperCard(modifier = Modifier.fillMaxWidth()) {
                        Column(modifier = Modifier.padding(PenpalSpacing.card)) {
                            Row(
                                modifier = Modifier.fillMaxWidth(),
                                horizontalArrangement = Arrangement.SpaceBetween,
                                verticalAlignment = Alignment.CenterVertically
                            ) {
                                Text(
                                    text = stringResource(R.string.memory_disable_all),
                                    style = MaterialTheme.typography.bodyLarge,
                                    modifier = Modifier.weight(1f)
                                )
                                Switch(
                                    checked = disabledAll,
                                    onCheckedChange = { viewModel.setDisabledAll(it) },
                                    enabled = !busy && !loading
                                )
                            }
                            Spacer(modifier = Modifier.height(4.dp))
                            Text(
                                text = stringResource(R.string.memory_disable_all_hint),
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                        }
                    }
                }
            }

            // ---- The memories themselves ----
            when {
                loading -> item {
                    Row(
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(PenpalSpacing.tight)
                    ) {
                        CircularProgressIndicator(
                            modifier = Modifier.padding(end = 4.dp),
                            strokeWidth = 2.dp
                        )
                        Text(
                            text = stringResource(R.string.memory_loading),
                            style = MaterialTheme.typography.bodyMedium,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }
                }
                memories == null && selectedCharacterId != null -> item {
                    // Load failed (the notice said why): offer a retry
                    // instead of pretending there are no memories.
                    OutlinedButton(onClick = { viewModel.load() }) {
                        Text(text = stringResource(R.string.action_retry))
                    }
                }
                memories.isNullOrEmpty() && selectedCharacterId != null -> item {
                    Text(
                        text = stringResource(R.string.memory_empty),
                        style = MaterialTheme.typography.bodyMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                }
                else -> items(memories.orEmpty(), key = { it.id }) { memory ->
                    PaperCard(modifier = Modifier.fillMaxWidth()) {
                        Column(modifier = Modifier.padding(PenpalSpacing.card)) {
                            Row(
                                verticalAlignment = Alignment.CenterVertically,
                                horizontalArrangement = Arrangement.spacedBy(PenpalSpacing.tight)
                            ) {
                                PostmarkLabel(text = memoryKindLabel(memory.kind))
                                if (memory.disabled == true) {
                                    PostmarkLabel(
                                        text = stringResource(R.string.memory_item_disabled)
                                    )
                                }
                                if (memory.faded == true) {
                                    PostmarkLabel(
                                        text = stringResource(R.string.memory_item_faded)
                                    )
                                }
                                Spacer(modifier = Modifier.weight(1f))
                                memory.createdAt?.takeIf { it.isNotBlank() }?.let { createdAt ->
                                    Text(
                                        text = stringResource(
                                            R.string.memory_created_at,
                                            formatDateShanghai(createdAt)
                                        ),
                                        style = MaterialTheme.typography.bodySmall,
                                        color = MaterialTheme.colorScheme.onSurfaceVariant
                                    )
                                }
                            }
                            Spacer(modifier = Modifier.height(PenpalSpacing.tight))
                            Text(
                                text = memory.text,
                                style = MaterialTheme.typography.bodyLarge
                            )
                            Row(
                                modifier = Modifier.fillMaxWidth(),
                                horizontalArrangement = Arrangement.End
                            ) {
                                TextButton(
                                    onClick = { pendingDelete = memory },
                                    enabled = !busy
                                ) {
                                    Text(text = stringResource(R.string.memory_delete))
                                }
                            }
                        }
                    }
                }
            }
            item { Spacer(modifier = Modifier.height(PenpalSpacing.section)) }
        }
    }
}
