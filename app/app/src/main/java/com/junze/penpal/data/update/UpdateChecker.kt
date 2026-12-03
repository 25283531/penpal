package com.junze.penpal.data.update

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.OkHttpClient
import okhttp3.Request
import java.util.concurrent.TimeUnit
import com.junze.penpal.data.api.CertificatePins

/**
 * Fetches version.json over the existing OkHttp stack (no new
 * network library). Returns null on every failure — no network,
 * non-200, missing file, bad JSON — so callers can fail silently
 * (auto check) or show one generic message (manual check).
 * The URL is a fixed Alist direct link, anonymous-readable.
 */
class UpdateChecker(
    private val client: OkHttpClient = defaultClient()
) {
    suspend fun fetch(): VersionInfo? = withContext(Dispatchers.IO) {
        try {
            val request = Request.Builder().url(VERSION_JSON_URL).get().build()
            client.newCall(request).execute().use { response ->
                if (!response.isSuccessful) return@withContext null
                parseVersionJson(response.body?.string())
            }
        } catch (_: Exception) {
            null
        }
    }

    companion object {
        const val VERSION_JSON_URL =
            "https://152.136.230.132:32124/d/friend/version.json"

        private fun defaultClient(): OkHttpClient = CertificatePins.pinnedClientBuilder()
            .connectTimeout(10, TimeUnit.SECONDS)
            .readTimeout(10, TimeUnit.SECONDS)
            .build()
    }
}
