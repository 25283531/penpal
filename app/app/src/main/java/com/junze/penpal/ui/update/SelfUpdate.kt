package com.junze.penpal.ui.update

import androidx.compose.runtime.Composable
import com.junze.penpal.ui.components.Notice
import kotlinx.coroutines.flow.StateFlow

/**
 * Self-update, split by distribution flavor (Play build compliance,
 * 2026-12-22 audit batch A):
 *
 *  - `direct` flavor (sideloaded APK): the full in-app update flow —
 *    version.json check, APK download, REQUEST_INSTALL_PACKAGES +
 *    FileProvider install. Its code lives in `src/direct/`
 *    (data/update, ui/update) and its permission/provider in
 *    `src/direct/AndroidManifest.xml`.
 *  - `play` flavor (Google Play): NO self-update at all. Play policy
 *    forbids updating outside Play's own mechanism and restricts
 *    REQUEST_INSTALL_PACKAGES to apps whose core function is
 *    installing packages, so the play variant must not merely hide
 *    the entry — the update code and the permission are not compiled
 *    / merged into it in the first place. Updates arrive via Play.
 *
 * Shared (main) code only ever sees this interface. Each flavor
 * provides its own `rememberSelfUpdateHandle(app)` (direct:
 * SelfUpdateDirect.kt, play: SelfUpdatePlay.kt); exactly one of them
 * is compiled into any given variant.
 */
interface SelfUpdateHandle {

    /** True only in the direct flavor. The Me page shows its
     * "check for updates" entry only when this is true — in the play
     * flavor there is no entry, not a disabled one. */
    val enabled: Boolean

    /** One-shot message for the manual flow / failures, shown by the
     * Me screen's snackbar. Always null in the play flavor. */
    val manualMessage: StateFlow<Notice?>

    /** True while a check or download is in flight (Me entry label /
     * enabled state). Always false in the play flavor. */
    @Composable
    fun isBusy(): Boolean

    /** Automatic check on entering Home. No-op in the play flavor. */
    fun checkAuto()

    /** Manual check from the Me page. No-op in the play flavor. */
    fun checkManual()

    fun clearManualMessage()

    /** Update dialogs overlaying the scaffold (available / download
     * progress) plus, in the direct flavor, firing the APK installer
     * once a verified download is ready. Renders nothing in the play
     * flavor. Must be called unconditionally from the scaffold so
     * composition (and the direct flavor's activity-result launcher)
     * stays stable. */
    @Composable
    fun Dialogs(language: String)
}
