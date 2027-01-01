package com.junze.penpal.data.api

import okhttp3.Interceptor
import okhttp3.OkHttpClient
import okhttp3.Response
import java.io.IOException
import java.util.concurrent.TimeUnit

/**
 * Shared OkHttp builder for every request to api.slowfriend.app:
 * the API client, the update checker/downloader and Coil image
 * loading (via PenpalApp) all build from here, so TLS behaviour
 * stays identical across callers.
 *
 * NO certificate pinning (2026-12-20, Slowfriend launch): the API
 * is fronted by a Cloudflare Tunnel, so the edge certificate is
 * issued and rotated by Cloudflare across several public CAs
 * (Google Trust Services, Let's Encrypt, SSL.com). Pinning any
 * one CA root would brick the app whenever Cloudflare rotates
 * the edge certificate to another CA. The previous Let's Encrypt
 * root pins only made sense for the self-hosted IP endpoint
 * (152.136.230.132), which is retired.
 *
 * Trust therefore comes from the Android system CA store plus
 * hostname verification, the standard posture for store apps.
 * Revisit pinning only if the API moves back to a first-party
 * certificate whose chain we control end to end.
 *
 * Fault tolerance (2027-01-02): on lossy mobile links (observed on
 * China Unicom data: phone -> Cloudflare edge -> Tunnel -> Singapore)
 * OkHttp's 10s defaults were exhausted by packet loss alone and the
 * app reported "server unreachable" while the server was healthy.
 * Timeouts are widened (connect 20s / read 30s / write 30s) and
 * idempotent GET/HEAD requests retry twice with growing backoff.
 * Write requests (POST/PUT/DELETE, e.g. sending a letter) are NEVER
 * retried here — a blind retry could duplicate a letter or a
 * payment verification; callers surface the failure instead.
 */
object HttpClients {

    const val CONNECT_TIMEOUT_SECONDS = 20L
    const val READ_TIMEOUT_SECONDS = 30L
    const val WRITE_TIMEOUT_SECONDS = 30L

    /** One shared builder; callers add their own interceptors and
     * then build. Timeouts/retry are set here so every caller
     * (API, update check, Coil) gets the same resilience. */
    fun sharedClientBuilder(): OkHttpClient.Builder = OkHttpClient.Builder()
        .connectTimeout(CONNECT_TIMEOUT_SECONDS, TimeUnit.SECONDS)
        .readTimeout(READ_TIMEOUT_SECONDS, TimeUnit.SECONDS)
        .writeTimeout(WRITE_TIMEOUT_SECONDS, TimeUnit.SECONDS)
        .retryOnConnectionFailure(true)
        .addInterceptor(IdempotentRetryInterceptor())
}

/**
 * Retries idempotent requests (GET/HEAD only) on transport failure
 * (IOException: timeout, reset, DNS) or a transient gateway status
 * (502/503/504 from the Cloudflare edge while the tunnel reconnects).
 * At most [maxRetries] extra attempts, sleeping backoff[attempt]
 * between them. Non-idempotent methods pass through untouched, and
 * a final gateway response is returned as-is (body unconsumed by us
 * beyond closing the discarded intermediate responses).
 */
class IdempotentRetryInterceptor(
    private val maxRetries: Int = 2,
    private val backoffMs: List<Long> = listOf(800L, 2_000L),
    private val sleeper: (Long) -> Unit = { Thread.sleep(it) }
) : Interceptor {

    override fun intercept(chain: Interceptor.Chain): Response {
        val request = chain.request()
        if (request.method != "GET" && request.method != "HEAD") {
            return chain.proceed(request)
        }
        var attempt = 0
        while (true) {
            try {
                val response = chain.proceed(request)
                if (response.code in TRANSIENT_GATEWAY_CODES && attempt < maxRetries) {
                    response.close()
                    sleepBeforeRetry(chain, attempt)
                    attempt++
                    continue
                }
                return response
            } catch (e: IOException) {
                if (attempt >= maxRetries || chain.call().isCanceled()) throw e
                sleepBeforeRetry(chain, attempt)
                attempt++
            }
        }
    }

    /** Sleep between attempts, honouring cancellation: a call cancelled
     * before or during the backoff must never fire another attempt. */
    private fun sleepBeforeRetry(chain: Interceptor.Chain, attempt: Int) {
        if (chain.call().isCanceled()) throw IOException("Canceled")
        try {
            sleeper(backoffFor(attempt))
        } catch (e: InterruptedException) {
            Thread.currentThread().interrupt()
            throw IOException("Canceled", e)
        }
        if (chain.call().isCanceled()) throw IOException("Canceled")
    }

    private fun backoffFor(attempt: Int): Long =
        backoffMs.getOrElse(attempt) { backoffMs.lastOrNull() ?: 0L }

    companion object {
        val TRANSIENT_GATEWAY_CODES = setOf(502, 503, 504)
    }
}
