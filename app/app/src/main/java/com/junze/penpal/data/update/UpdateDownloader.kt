package com.junze.penpal.data.update

import android.app.DownloadManager
import android.content.Context
import android.net.Uri
import android.os.Environment
import java.io.File

/**
 * Downloads the update APK with the system DownloadManager
 * (resumable, survives the app being killed, shows its own
 * notification with progress).
 *
 * Destination: the app-private external files dir
 * (`getExternalFilesDir(DIRECTORY_DOWNLOADS)/penpal-update.apk`).
 * Chosen over the public Downloads dir because it needs no storage
 * permission on any API level, the file is private to this app, and
 * FileProvider can serve it to the package installer. The file is
 * overwritten on every new download, so a stale APK can never be
 * installed by mistake.
 */
class UpdateDownloader(private val context: Context) {

    /** Enqueues the download; returns the DownloadManager id, or
     * null when enqueueing itself failed. */
    fun enqueue(info: VersionInfo): Long? {
        return try {
            val manager =
                context.getSystemService(Context.DOWNLOAD_SERVICE) as DownloadManager
            val request = DownloadManager.Request(Uri.parse(info.apkUrl))
                .setTitle(context.getString(com.junze.penpal.R.string.app_name))
                .setDescription(
                    context.getString(
                        com.junze.penpal.R.string.update_downloading
                    )
                )
                .setNotificationVisibility(
                    DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED
                )
                .setDestinationInExternalFilesDir(
                    context,
                    Environment.DIRECTORY_DOWNLOADS,
                    APK_FILE_NAME
                )
                .setAllowedOverMetered(true)
                .setAllowedOverRoaming(false)
            manager.enqueue(request)
        } catch (_: Exception) {
            null
        }
    }

    /**
     * Current progress 0..100, or null when the download is gone /
     * failed (caller treats null as failure). Returns 100 only when
     * DownloadManager reports STATUS_SUCCESSFUL.
     */
    fun progress(downloadId: Long): Int? {
        val manager =
            context.getSystemService(Context.DOWNLOAD_SERVICE) as DownloadManager
        val query = DownloadManager.Query().setFilterById(downloadId)
        return try {
            manager.query(query).use { cursor ->
                if (!cursor.moveToFirst()) return null
                val status = cursor.getInt(
                    cursor.getColumnIndexOrThrow(DownloadManager.COLUMN_STATUS)
                )
                when (status) {
                    DownloadManager.STATUS_SUCCESSFUL -> 100
                    DownloadManager.STATUS_FAILED -> null
                    DownloadManager.STATUS_PENDING,
                    DownloadManager.STATUS_PAUSED,
                    DownloadManager.STATUS_RUNNING -> {
                        val total = cursor.getLong(
                            cursor.getColumnIndexOrThrow(
                                DownloadManager.COLUMN_TOTAL_SIZE_BYTES
                            )
                        )
                        val done = cursor.getLong(
                            cursor.getColumnIndexOrThrow(
                                DownloadManager.COLUMN_BYTES_DOWNLOADED_SO_FAR
                            )
                        )
                        if (total <= 0) 0
                        else ((done * 100L / total).coerceIn(0, 100)).toInt()
                    }
                    else -> null
                }
            }
        } catch (_: Exception) {
            null
        }
    }

    /** The downloaded file, only once the download succeeded. */
    fun downloadedFile(downloadId: Long): File? {
        if (progress(downloadId) != 100) return null
        val file = File(
            context.getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS),
            APK_FILE_NAME
        )
        return file.takeIf { it.isFile }
    }

    fun cancel(downloadId: Long) {
        runCatching {
            val manager =
                context.getSystemService(Context.DOWNLOAD_SERVICE) as DownloadManager
            manager.remove(downloadId)
        }
    }

    companion object {
        const val APK_FILE_NAME = "penpal-update.apk"
    }
}
