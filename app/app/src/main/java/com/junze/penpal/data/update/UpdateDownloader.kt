package com.junze.penpal.data.update

import android.content.Context
import com.junze.penpal.data.api.CertificatePins
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.withContext
import okhttp3.OkHttpClient
import okhttp3.Request
import java.io.File
import java.util.concurrent.TimeUnit

/**
 * Downloads the update APK by streaming it to internal storage
 * (`filesDir/penpal-update.apk`) with the pinned client.
 *
 * Audit low-risk: the APK used to go to the app-private EXTERNAL
 * files dir via DownloadManager, where on Android 10 and below any
 * app with storage permission could read or replace it between the
 * hash check and the install. Internal storage is private to this
 * app (and excluded from backup), so the verified file is the file
 * that gets installed. DownloadManager cannot target internal
 * storage, so the download is a plain OkHttp stream instead — it
 * still reports progress, and cancelling the coroutine deletes the
 * partial file so a stale APK can never be installed by mistake.
 * The file is overwritten on every new download.
 */
class UpdateDownloader(
    private val context: Context,
    private val client: OkHttpClient = defaultClient()
) {

    /**
     * Streams [info]'s APK to internal storage, calling [onProgress]
     * with 0..100 as bytes arrive. Returns the file on success, null
     * on any failure (network, non-200, empty body, I/O error). A
     * cancelled download deletes the partial file and rethrows the
     * CancellationException; a failed one deletes it and returns null.
     * The caller still runs [verifyDownloadedApk] before installing.
     */
    suspend fun download(info: VersionInfo, onProgress: (Int) -> Unit): File? =
        withContext(Dispatchers.IO) {
            val file = File(context.filesDir, APK_FILE_NAME)
            try {
                val request = Request.Builder().url(info.apkUrl).build()
                client.newCall(request).execute().use { response ->
                    if (!response.isSuccessful) return@withContext null
                    val body = response.body ?: return@withContext null
                    val total = body.contentLength()
                    body.byteStream().use { input ->
                        file.outputStream().use { output ->
                            val buffer = ByteArray(BUFFER_SIZE)
                            var read: Int
                            var done = 0L
                            while (input.read(buffer).also { read = it } != -1) {
                                ensureActive()
                                output.write(buffer, 0, read)
                                done += read
                                if (total > 0) {
                                    onProgress(
                                        ((done * 100L / total).coerceIn(0, 100)).toInt()
                                    )
                                }
                            }
                        }
                    }
                }
                onProgress(100)
                file.takeIf { it.isFile }
            } catch (e: CancellationException) {
                file.delete()
                throw e
            } catch (_: Exception) {
                file.delete()
                null
            }
        }

    /** The downloaded file, only once the download succeeded. */
    fun downloadedFile(): File? {
        val file = File(context.filesDir, APK_FILE_NAME)
        return file.takeIf { it.isFile }
    }

    companion object {
        const val APK_FILE_NAME = "penpal-update.apk"
        private const val BUFFER_SIZE = 8192

        private fun defaultClient(): OkHttpClient = CertificatePins.pinnedClientBuilder()
            .connectTimeout(10, TimeUnit.SECONDS)
            .readTimeout(60, TimeUnit.SECONDS)
            .build()
    }
}
