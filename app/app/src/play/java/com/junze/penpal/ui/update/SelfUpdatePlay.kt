package com.junze.penpal.ui.update

import androidx.compose.runtime.Composable
import com.junze.penpal.PenpalApp
import com.junze.penpal.ui.components.Notice
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow

/**
 * Play-flavor self-update: deliberately nothing.
 *
 * Google Play forbids updating an app outside Play's own mechanism
 * and restricts REQUEST_INSTALL_PACKAGES to apps whose core
 * function is installing packages, so the play variant ships with
 * no update check, no download, no installer and no such
 * permission (the direct flavor keeps all of it in `src/direct/`).
 * The Me page hides its "check for updates" entry entirely
 * ([SelfUpdateHandle.enabled] is false); updates arrive via Play.
 * See [SelfUpdateHandle].
 */
@Composable
fun rememberSelfUpdateHandle(app: PenpalApp): SelfUpdateHandle = PlaySelfUpdateHandle

private object PlaySelfUpdateHandle : SelfUpdateHandle {

    override val enabled: Boolean = false

    override val manualMessage: StateFlow<Notice?> = MutableStateFlow(null)

    @Composable
    override fun isBusy(): Boolean = false

    override fun checkAuto() = Unit

    override fun checkManual() = Unit

    override fun clearManualMessage() = Unit

    @Composable
    override fun Dialogs(language: String) = Unit
}
