package com.junze.penpal.data.api

import okhttp3.OkHttpClient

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
 */
object HttpClients {

    /** One shared builder; callers add their own interceptors /
     * timeouts and then build. */
    fun sharedClientBuilder(): OkHttpClient.Builder = OkHttpClient.Builder()
}
