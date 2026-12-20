package com.junze.penpal.data.api

import okhttp3.CertificatePinner
import okhttp3.OkHttpClient

/**
 * TLS certificate pinning for 152.136.230.132 (audit M13).
 *
 * Both the API client and the update checker (and Coil image
 * loading, via PenpalApp) share this one pinned builder, so no
 * request to the server can go out with default system-CA trust.
 *
 * WHAT IS PINNED — and what deliberately is not:
 * The server's certificate is a Let's Encrypt short-lived cert
 * (2026-11-30 → 2026-12-07, renewed about weekly), so the LEAF
 * public key is NEVER pinned: it changes at every renewal and
 * pinning it would brick the app on the next renewal. What is
 * pinned are the public keys (SPKI) of the long-lived ROOTS in the
 * chain — they only change if Let's Encrypt replaces its roots,
 * which is announced years in advance:
 *
 * - ISRG Root X2 (in the live chain served 2026-12-03, valid to
 *   2032-09-02): sha256/diGVwiVYbubAI3RW4hB9xU8e/CH2GnkuvVFZE8zmgzI=
 * - Root YE, Let's Encrypt's newer root (in the live chain served
 *   2026-12-03, valid to 2032-09-02):
 *   sha256/sCkq5UWXjg+7mKu9lMhhYF5bGLsy7VI/UNW3tccdR7w=
 * - ISRG Root X1 (backup: the ultimate anchor in the system trust
 *   store, valid to 2035; not in the presented chain today, but
 *   matches if the server ever serves the X1-rooted chain variant):
 *   sha256/C5+lpZ7tcVwmwQIMcRtPbsQtWLABXhQzejna0wHFr8M=
 *
 * OkHttp passes the connection if ANY pin matches ANY certificate
 * in the presented chain, so two of the three match today and the
 * third is a spare. The intermediate (YE2, valid to 2028) is not
 * pinned — the roots above already cover any intermediate LE
 * issues under them.
 *
 * HOW THE PINS WERE COMPUTED (recompute the same way if the chain
 * ever changes — never copy a pin from a web page):
 *   echo | openssl s_client -connect 152.136.230.132:32123 \
 *     -servername 152.136.230.132 -showcerts
 *   # for each certificate in the chain:
 *   openssl x509 -pubkey -noout | openssl pkey -pubin -outform der \
 *     | openssl dgst -sha256 -binary | base64
 * The X1 pin was cross-checked against the ISRG Root X1 certificate
 * published at https://letsencrypt.org/certs/isrgrootx1.pem (same
 * SHA-256 fingerprint 96:BC:EC:06:26:49:76:F3:74:60:77:9A:CF:28:C5:
 * A7:CF:E8:A3:C0:AA:E1:1A:8F:FC:EE:05:C0:BD:DF:08:C6).
 */
object CertificatePins {

    const val HOST = "api.slowfriend.app"

    /** ISRG Root X2 SPKI (live chain, 2026-12-03). */
    const val PIN_ISRG_ROOT_X2 = "sha256/diGVwiVYbubAI3RW4hB9xU8e/CH2GnkuvVFZE8zmgzI="

    /** Let's Encrypt Root YE SPKI (live chain, 2026-12-03). */
    const val PIN_ROOT_YE = "sha256/sCkq5UWXjg+7mKu9lMhhYF5bGLsy7VI/UNW3tccdR7w="

    /** ISRG Root X1 SPKI (backup anchor, system trust store). */
    const val PIN_ISRG_ROOT_X1 = "sha256/C5+lpZ7tcVwmwQIMcRtPbsQtWLABXhQzejna0wHFr8M="

    fun certificatePinner(): CertificatePinner = CertificatePinner.Builder()
        .add(HOST, PIN_ISRG_ROOT_X2)
        .add(HOST, PIN_ROOT_YE)
        .add(HOST, PIN_ISRG_ROOT_X1)
        .build()

    /** One shared builder: API, update check and image loading all
     * pin to the same roots. Callers add their own interceptors /
     * timeouts and then build. */
    fun pinnedClientBuilder(): OkHttpClient.Builder = OkHttpClient.Builder()
        .certificatePinner(certificatePinner())
}
