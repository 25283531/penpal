package com.junze.penpal.ui.update

import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.platform.LocalContext
import androidx.lifecycle.viewmodel.compose.viewModel
import com.junze.penpal.PenpalApp
import com.junze.penpal.data.update.ApkInstaller
import com.junze.penpal.ui.components.Notice
import com.junze.penpal.vmFactory
import java.io.File
import kotlinx.coroutines.flow.StateFlow

/**
 * Direct-flavor (sideloaded APK) self-update: the real flow.
 * See [SelfUpdateHandle] for why this exists only in `src/direct/`.
 *
 * The ViewModel is created here, at scaffold level, so the auto
 * check (Home entry), the manual check (Me page) and the dialogs
 * all share one instance / one state, exactly as before the flavor
 * split.
 */
@Composable
fun rememberSelfUpdateHandle(app: PenpalApp): SelfUpdateHandle {
    val updateViewModel: AppUpdateViewModel = viewModel(
        factory = vmFactory { AppUpdateViewModel(app, app.settings) }
    )
    return remember(updateViewModel) { DirectSelfUpdateHandle(updateViewModel) }
}

private class DirectSelfUpdateHandle(
    private val updateViewModel: AppUpdateViewModel
) : SelfUpdateHandle {

    override val enabled: Boolean = true

    override val manualMessage: StateFlow<Notice?> = updateViewModel.manualMessage

    @Composable
    override fun isBusy(): Boolean {
        val state by updateViewModel.state.collectAsState()
        return state is UpdateUiState.Checking ||
            state is UpdateUiState.Downloading
    }

    override fun checkAuto() = updateViewModel.checkAuto()

    override fun checkManual() = updateViewModel.checkManual()

    override fun clearManualMessage() = updateViewModel.clearManualMessage()

    @Composable
    override fun Dialogs(language: String) {
        val updateState by updateViewModel.state.collectAsState()
        val context = LocalContext.current

        // Unknown-sources round-trip: when the user has not allowed
        // this app to install APKs yet, they are sent to Settings; on
        // return the pending APK install is retried (or they get one
        // message).
        val unknownSourcesLauncher = rememberLauncherForActivityResult(
            ActivityResultContracts.StartActivityForResult()
        ) {
            val pending = updateViewModel.pendingInstallFile
                ?: return@rememberLauncherForActivityResult
            if (ApkInstaller.canInstallUnknownSources(context)) {
                runCatching {
                    context.startActivity(ApkInstaller.installIntent(context, pending))
                }.onFailure { updateViewModel.reportInstallFailed() }
            } else {
                updateViewModel.clearPendingInstall()
            }
        }

        fun tryInstall(file: File) {
            if (ApkInstaller.canInstallUnknownSources(context)) {
                runCatching {
                    context.startActivity(ApkInstaller.installIntent(context, file))
                }.onFailure { updateViewModel.reportInstallFailed() }
                updateViewModel.markInstallStarted(file)
            } else {
                updateViewModel.markInstallStarted(file)
                unknownSourcesLauncher.launch(
                    ApkInstaller.unknownSourcesSettingsIntent(context)
                )
            }
        }

        // A verified download hands the APK to the installer exactly once.
        LaunchedEffect(updateState) {
            val ready = updateState as? UpdateUiState.ReadyToInstall
                ?: return@LaunchedEffect
            tryInstall(ready.file)
        }

        // Update dialogs overlay whichever tab is open (auto check
        // fires from Home, manual check from Me — one shared state).
        when (val state = updateState) {
            is UpdateUiState.Available -> UpdateDialog(
                info = state.info,
                language = language,
                onUpdateNow = { updateViewModel.startDownload() },
                onLater = { updateViewModel.dismissUpdate() }
            )
            is UpdateUiState.Downloading -> UpdateDownloadDialog(
                progress = state.progress,
                onCancel = { updateViewModel.cancelDownload() }
            )
            else -> Unit
        }
    }
}
