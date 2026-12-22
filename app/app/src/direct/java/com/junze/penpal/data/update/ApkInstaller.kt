package com.junze.penpal.data.update

import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.core.content.FileProvider
import java.io.File

/**
 * Fires the system package installer for a downloaded APK, via
 * FileProvider (no file:// URIs — those are blocked since Android 7).
 * Requires the REQUEST_INSTALL_PACKAGES manifest permission and the
 * FileProvider entry (see AndroidManifest.xml + res/xml/file_paths.xml).
 *
 * Unknown-sources flow: on Android 8+ the user must allow this app
 * to install unknown apps once ([canInstallUnknownSources] is false
 * until they do). The caller guides them to Settings with
 * [unknownSourcesSettingsIntent] and retries after they come back.
 */
object ApkInstaller {

    /** True when the app may already install APKs (Android < 8, or
     * the user already allowed it in Settings). */
    fun canInstallUnknownSources(context: Context): Boolean =
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            context.packageManager.canRequestPackageInstalls()
        } else {
            true
        }

    /** Intent for the system "Allow installing unknown apps" page
     * for this app. */
    fun unknownSourcesSettingsIntent(context: Context): Intent =
        Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES).apply {
            data = Uri.parse("package:${context.packageName}")
        }

    /** ACTION_VIEW install intent for [apkFile]. Caller must have
     * checked [canInstallUnknownSources] first (or handle the
     * system refusing it). */
    fun installIntent(context: Context, apkFile: File): Intent {
        val uri = FileProvider.getUriForFile(
            context,
            "${context.packageName}.fileprovider",
            apkFile
        )
        return Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(uri, "application/vnd.android.package-archive")
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
    }
}
