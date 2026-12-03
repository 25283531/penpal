package com.junze.penpal.ui.update

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import com.junze.penpal.R
import com.junze.penpal.data.update.VersionInfo
import com.junze.penpal.ui.components.LocaleHelper

/**
 * The update prompt. Shows the new version name and the changelog
 * in the app's current language. A mandatory update has only
 * "Update now" and cannot be dismissed — not by the back key, not
 * by tapping outside, and there is no "Later" button.
 */
@Composable
fun UpdateDialog(
    info: VersionInfo,
    language: String,
    onUpdateNow: () -> Unit,
    onLater: () -> Unit
) {
    val mandatory = info.mandatory
    if (mandatory) {
        BackHandler(enabled = true) { /* mandatory: back must not dismiss */ }
    }
    AlertDialog(
        onDismissRequest = { if (!mandatory) onLater() },
        properties = androidx.compose.ui.window.DialogProperties(
            dismissOnBackPress = !mandatory,
            dismissOnClickOutside = !mandatory
        ),
        title = {
            Text(text = stringResource(R.string.update_available_title, info.versionName))
        },
        text = {
            Column {
                val changelog = info.changelogFor(
                    LocaleHelper.isEnglish(language)
                )
                if (changelog.isNotBlank()) {
                    Text(text = changelog)
                }
                if (mandatory) {
                    Spacer(modifier = Modifier.height(8.dp))
                    Text(text = stringResource(R.string.update_mandatory_note))
                }
            }
        },
        confirmButton = {
            TextButton(onClick = onUpdateNow) {
                Text(text = stringResource(R.string.update_update_now))
            }
        },
        dismissButton = if (mandatory) {
            null
        } else {
            {
                TextButton(onClick = onLater) {
                    Text(text = stringResource(R.string.update_later))
                }
            }
        }
    )
}

/** Download progress: the DownloadManager notification shows the
 * same progress in the status bar; this dialog keeps it visible
 * inside the app too. Cancellable — cancelling stops the download. */
@Composable
fun UpdateDownloadDialog(
    progress: Int,
    onCancel: () -> Unit
) {
    AlertDialog(
        onDismissRequest = onCancel,
        title = {
            Text(text = stringResource(R.string.update_downloading))
        },
        text = {
            Column(modifier = Modifier.padding(top = 8.dp)) {
                LinearProgressIndicator(
                    progress = { progress / 100f },
                    modifier = Modifier.fillMaxWidth()
                )
                Spacer(modifier = Modifier.height(8.dp))
                Text(
                    text = stringResource(R.string.update_download_progress, progress)
                )
            }
        },
        confirmButton = {
            TextButton(onClick = onCancel) {
                Text(text = stringResource(R.string.common_cancel))
            }
        }
    )
}
