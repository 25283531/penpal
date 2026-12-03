package com.junze.penpal.ui.update

import android.app.Application
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.junze.penpal.BuildConfig
import com.junze.penpal.R
import com.junze.penpal.data.prefs.SettingsStore
import com.junze.penpal.data.update.ApkInstaller
import com.junze.penpal.data.update.UpdateChecker
import com.junze.penpal.data.update.UpdateDownloader
import com.junze.penpal.data.update.VersionInfo
import com.junze.penpal.data.update.isUpdateAvailable
import com.junze.penpal.data.update.shouldAutoCheckToday
import com.junze.penpal.data.update.verifyDownloadedApk
import com.junze.penpal.ui.components.Notice
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import java.io.File
import java.time.LocalDate

sealed interface UpdateUiState {
    /** Nothing to show. */
    data object Idle : UpdateUiState

    /** A check is in flight (auto or manual). */
    data object Checking : UpdateUiState

    /** A newer version exists — show the update dialog. */
    data class Available(val info: VersionInfo) : UpdateUiState

    /** Download in progress, 0..100. */
    data class Downloading(val progress: Int) : UpdateUiState

    /** Download finished and verified — the scaffold fires the
     * installer for this file (see MainActivity). */
    data class ReadyToInstall(val file: File) : UpdateUiState
}

/**
 * Owns the whole update flow: auto check (at most one non-mandatory
 * popup a day; mandatory updates check on every Home entry),
 * manual check, download with progress, and verification.
 *
 * Auto check is silent on every failure: no network, missing
 * version.json, bad JSON — the state just returns to Idle. The
 * "last auto-check date" is recorded only after the user has acted
 * on the popup (dismiss / start download) or when the check finds
 * nothing to show, so a failed attempt — or an app killed with the
 * dialog unseen — retries on the next Home visit instead of losing
 * the whole day. Mandatory updates never record the date.
 *
 * Manual check always answers: "already the latest" or the update
 * dialog, or one failure message via [manualMessage] (consumed by
 * the Me screen's snackbar). Download / verify / install failures
 * likewise surface one message and never fail silently.
 */
class AppUpdateViewModel(
    application: Application,
    private val settings: SettingsStore,
    private val checker: UpdateChecker = UpdateChecker(),
    private val downloader: UpdateDownloader = UpdateDownloader(application)
) : ViewModel() {

    private val _state = MutableStateFlow<UpdateUiState>(UpdateUiState.Idle)
    val state: StateFlow<UpdateUiState> = _state

    /** One-shot message for the manual flow / failures (null = none).
     * The Me screen shows it in its snackbar and calls
     * [clearManualMessage]. */
    private val _manualMessage = MutableStateFlow<Notice?>(null)
    val manualMessage: StateFlow<Notice?> = _manualMessage

    /** APK waiting for the user to allow unknown-sources installs
     * in Settings; the scaffold retries installing it on return. */
    var pendingInstallFile: File? = null
        private set

    private var downloadJob: Job? = null

    /** Automatic check on entering Home. Safe to call on every Home visit.
     *
     * Audit M14: the "last auto-check date" used to be recorded BEFORE
     * the update dialog was shown, so killing the app with the dialog
     * up silenced the rest of the day. It is now recorded only after
     * the user has actually acted on the dialog (see [dismissUpdate]
     * / [startDownload]) — or when the check finds nothing to show,
     * where recording loses nothing. A mandatory update never records
     * the date at all and skips the once-a-day throttle: the fetch
     * runs on every Home entry, so a mandatory update published
     * after a non-mandatory one was dismissed the same day still
     * shows up immediately. */
    fun checkAuto() {
        if (_state.value != UpdateUiState.Idle) return
        viewModelScope.launch {
            val today = LocalDate.now().toString()
            _state.value = UpdateUiState.Checking
            val info = checker.fetch()
            if (info == null) {
                // Silent failure: no popup, no error, no date recorded.
                _state.value = UpdateUiState.Idle
                return@launch
            }
            if (!isUpdateAvailable(BuildConfig.VERSION_CODE, info)) {
                // Nothing to show: recording the date loses nothing.
                settings.saveLastAutoUpdateCheckDate(today)
                _state.value = UpdateUiState.Idle
                return@launch
            }
            if (info.mandatory) {
                // Mandatory updates bypass the once-a-day throttle
                // entirely: no date is ever recorded for them, and
                // the dialog shows on every Home entry until installed.
                _state.value = UpdateUiState.Available(info)
                return@launch
            }
            // Non-mandatory: at most one popup a day. The date is
            // recorded only once the user acts on the dialog
            // (dismiss / start download), so killing the app with
            // the dialog unseen does not silence the rest of the day.
            val last = settings.lastAutoUpdateCheckDate.first()
            if (!shouldAutoCheckToday(last, today)) {
                _state.value = UpdateUiState.Idle
                return@launch
            }
            _state.value = UpdateUiState.Available(info)
        }
    }

    /** Manual check from the Me page: always gives an answer. */
    fun checkManual() {
        if (_state.value == UpdateUiState.Checking) return
        downloadJob?.cancel()
        viewModelScope.launch {
            _state.value = UpdateUiState.Checking
            val info = checker.fetch()
            when {
                info == null -> {
                    _manualMessage.value = Notice(R.string.update_check_failed)
                    _state.value = UpdateUiState.Idle
                }
                isUpdateAvailable(BuildConfig.VERSION_CODE, info) -> {
                    _state.value = UpdateUiState.Available(info)
                }
                else -> {
                    _manualMessage.value = Notice(R.string.update_up_to_date)
                    _state.value = UpdateUiState.Idle
                }
            }
        }
    }

    /** Starts the download for the offered version, streaming the
     * APK to internal storage (see UpdateDownloader). The user has
     * acted on the dialog, so for a non-mandatory update this is
     * also when the once-a-day date is recorded (audit M14). */
    fun startDownload() {
        val info = (_state.value as? UpdateUiState.Available)?.info ?: return
        recordAutoCheckDate(info)
        _state.value = UpdateUiState.Downloading(0)
        downloadJob = viewModelScope.launch {
            val file = downloader.download(info) { progress ->
                _state.value = UpdateUiState.Downloading(progress)
            }
            when {
                file == null -> {
                    _manualMessage.value = Notice(R.string.update_download_failed)
                    _state.value = UpdateUiState.Idle
                }
                !verifyDownloadedApk(file, info.apkSize, info.apkSha256) -> {
                    _manualMessage.value = Notice(R.string.update_verify_failed)
                    _state.value = UpdateUiState.Idle
                }
                else -> _state.value = UpdateUiState.ReadyToInstall(file)
            }
        }
    }

    /**
     * Records "the user saw and acted on today's auto-check popup"
     * (audit M14). Mandatory updates never record it — they bypass
     * the once-a-day throttle and are re-checked on every Home entry.
     */
    private fun recordAutoCheckDate(info: VersionInfo) {
        if (info.mandatory) return
        viewModelScope.launch {
            settings.saveLastAutoUpdateCheckDate(LocalDate.now().toString())
        }
    }

    /** User cancelled the download (from the progress dialog). */
    fun cancelDownload() {
        downloadJob?.cancel()
        downloadJob = null
        _state.value = UpdateUiState.Idle
    }

    /** Dismisses the update dialog ("Later", or back press on a
     * non-mandatory update). The user has seen the popup, so for a
     * non-mandatory update this is when the once-a-day date is
     * recorded (audit M14) — the next auto popup waits until
     * tomorrow. A mandatory update has no Later button. */
    fun dismissUpdate() {
        val info = (_state.value as? UpdateUiState.Available)?.info
        if (info != null) recordAutoCheckDate(info)
        _state.value = UpdateUiState.Idle
    }

    /** The scaffold fired the installer for [UpdateUiState.ReadyToInstall].
     * Remembers the file so the unknown-sources round-trip can retry it. */
    fun markInstallStarted(file: File) {
        pendingInstallFile = file
        _state.value = UpdateUiState.Idle
    }

    /** Called when the user comes back from the unknown-sources
     * Settings page without allowing installs. */
    fun clearPendingInstall() {
        pendingInstallFile = null
        _manualMessage.value = Notice(R.string.update_install_blocked)
    }

    /** The installer intent itself could not be fired. */
    fun reportInstallFailed() {
        _manualMessage.value = Notice(R.string.update_install_failed)
    }

    fun clearManualMessage() {
        _manualMessage.value = null
    }
}

/** True when this app build may install APKs without a Settings trip. */
fun canInstallNow(application: Application): Boolean =
    ApkInstaller.canInstallUnknownSources(application)
