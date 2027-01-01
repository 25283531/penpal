package com.junze.penpal.data.api

import okhttp3.Call
import okhttp3.Connection
import okhttp3.Interceptor
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.ResponseBody.Companion.toResponseBody
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test
import java.io.IOException
import java.util.concurrent.TimeUnit

class IdempotentRetryInterceptorTest {

    private class FakeCall(private val req: Request) : Call {
        @Volatile var canceled = false
        override fun request(): Request = req
        override fun execute(): Response = throw UnsupportedOperationException()
        override fun enqueue(responseCallback: okhttp3.Callback) =
            throw UnsupportedOperationException()
        override fun cancel() { canceled = true }
        override fun isExecuted(): Boolean = true
        override fun isCanceled(): Boolean = canceled
        override fun timeout(): okio.Timeout = okio.Timeout()
        override fun clone(): Call = FakeCall(req)
    }

    private class FakeChain(
        private val req: Request,
        private val outcomes: ArrayDeque<() -> Response>
    ) : Interceptor.Chain {
        var calls = 0
        val fakeCall = FakeCall(req)
        override fun request(): Request = req
        override fun proceed(request: Request): Response {
            calls++
            return outcomes.removeFirst()()
        }
        override fun connection(): Connection? = null
        override fun call(): Call = fakeCall
        override fun connectTimeoutMillis(): Int = 0
        override fun withConnectTimeout(timeout: Int, unit: TimeUnit): Interceptor.Chain = this
        override fun readTimeoutMillis(): Int = 0
        override fun withReadTimeout(timeout: Int, unit: TimeUnit): Interceptor.Chain = this
        override fun writeTimeoutMillis(): Int = 0
        override fun withWriteTimeout(timeout: Int, unit: TimeUnit): Interceptor.Chain = this
    }

    private fun response(req: Request, code: Int): Response = Response.Builder()
        .request(req).protocol(Protocol.HTTP_1_1).code(code).message("m")
        .body("".toResponseBody(null)).build()

    private fun request(method: String): Request =
        Request.Builder().url("https://api.slowfriend.app/api/v1/characters")
            .method(method, if (method == "GET" || method == "HEAD") null
                else "".toRequestBody(null))
            .build()

    @Test fun getRetriesOnIoFailureThenSucceeds() {
        val req = request("GET")
        val sleeps = mutableListOf<Long>()
        val chain = FakeChain(req, ArrayDeque(listOf(
            { throw IOException("reset") },
            { throw IOException("timeout") },
            { response(req, 200) }
        )))
        val interceptor = IdempotentRetryInterceptor(sleeper = { sleeps += it })
        assertEquals(200, interceptor.intercept(chain).code)
        assertEquals(3, chain.calls)
        assertEquals(listOf(800L, 2_000L), sleeps)
    }

    @Test fun getGivesUpAfterTwoRetries() {
        val req = request("GET")
        val chain = FakeChain(req, ArrayDeque(listOf(
            { throw IOException("a") }, { throw IOException("b") }, { throw IOException("c") }
        )))
        val interceptor = IdempotentRetryInterceptor(sleeper = {})
        assertThrows(IOException::class.java) { interceptor.intercept(chain) }
        assertEquals(3, chain.calls)
    }

    @Test fun postIsNeverRetried() {
        val req = request("POST")
        val chain = FakeChain(req, ArrayDeque(listOf({ throw IOException("reset") })))
        val interceptor = IdempotentRetryInterceptor(sleeper = {})
        assertThrows(IOException::class.java) { interceptor.intercept(chain) }
        assertEquals(1, chain.calls)
    }

    @Test fun getRetriesOnTransientGateway() {
        val req = request("GET")
        val chain = FakeChain(req, ArrayDeque(listOf(
            { response(req, 503) }, { response(req, 200) }
        )))
        val interceptor = IdempotentRetryInterceptor(sleeper = {})
        assertEquals(200, interceptor.intercept(chain).code)
        assertEquals(2, chain.calls)
    }

    @Test fun cancelDuringBackoffStopsRetry() {
        val req = request("GET")
        val chain = FakeChain(req, ArrayDeque(listOf(
            { throw IOException("reset") }, { response(req, 200) }
        )))
        val interceptor = IdempotentRetryInterceptor(
            sleeper = { chain.fakeCall.cancel() })
        assertThrows(IOException::class.java) { interceptor.intercept(chain) }
        assertEquals(1, chain.calls)
    }

    @Test fun cancelDuringGatewayBackoffStopsRetry() {
        val req = request("GET")
        val chain = FakeChain(req, ArrayDeque(listOf(
            { response(req, 503) }, { response(req, 200) }
        )))
        val interceptor = IdempotentRetryInterceptor(
            sleeper = { chain.fakeCall.cancel() })
        assertThrows(IOException::class.java) { interceptor.intercept(chain) }
        assertEquals(1, chain.calls)
    }

    @Test fun timeoutsAreWidened() {
        val client = HttpClients.sharedClientBuilder().build()
        assertEquals(20_000, client.connectTimeoutMillis)
        assertEquals(30_000, client.readTimeoutMillis)
        assertEquals(30_000, client.writeTimeoutMillis)
    }
}
