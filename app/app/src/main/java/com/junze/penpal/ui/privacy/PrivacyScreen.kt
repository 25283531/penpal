package com.junze.penpal.ui.privacy

import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.junze.penpal.R
import com.junze.penpal.data.repository.PenpalRepository
import com.junze.penpal.ui.theme.PenpalSpacing
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.launch

class PrivacyViewModel(
    private val repository: PenpalRepository
) : ViewModel() {

    /** Latest policy text from the server (null until it loads). */
    private val _text = MutableStateFlow<String?>(null)
    val text: StateFlow<String?> = _text

    init {
        refresh()
    }

    fun refresh() {
        // UI language: LocaleHelper.apply() keeps Locale.getDefault()
        // in sync with the in-app choice (system locale by default).
        val lang = if (java.util.Locale.getDefault().language == "zh") "zh" else "en"
        viewModelScope.launch {
            repository.getPrivacy(lang).onSuccess { dto ->
                // Only accept the remote text when the server confirms
                // it returned the requested language. An older server
                // ignores ?lang= and returns Chinese with no lang
                // field; showing that in the English UI is the bug
                // being fixed, so fall back to the bundled copy
                // (res/raw-en in English) instead.
                if (dto.lang == lang) _text.value = dto.text
            }
        }
    }
}

/**
 * Shows the privacy policy. Loads it from GET /api/v1/privacy when online,
 * with a bundled copy as the offline fallback (same text as the server).
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun PrivacyScreen(
    viewModel: PrivacyViewModel,
    onBack: () -> Unit
) {
    val remoteText by viewModel.text.collectAsState()
    val context = LocalContext.current
    // Bundled fallback follows the UI language: res/raw (Chinese) or
    // res/raw-en (English), same text as the server summary.
    val fallbackText = stringResource(R.string.privacy_load_failed)
    val bundledText = remember {
        try {
            context.resources.openRawResource(R.raw.privacy_policy)
                .bufferedReader().readText()
        } catch (_: Exception) {
            fallbackText
        }
    }
    val text = remoteText ?: bundledText

    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text(text = stringResource(R.string.privacy_policy)) },
                navigationIcon = {
                    TextButton(onClick = onBack) { Text(text = stringResource(R.string.action_back)) }
                }
            )
        }
    ) { padding ->
        LazyColumn(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
                .padding(horizontal = PenpalSpacing.page)
        ) {
            item { Spacer(modifier = Modifier.height(PenpalSpacing.item)) }
            item {
                Text(
                    text = text,
                    style = MaterialTheme.typography.bodyLarge,
                    color = MaterialTheme.colorScheme.onSurface
                )
            }
            item { Spacer(modifier = Modifier.height(PenpalSpacing.section)) }
        }
    }
}
