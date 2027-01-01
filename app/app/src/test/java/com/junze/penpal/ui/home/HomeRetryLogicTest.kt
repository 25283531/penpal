package com.junze.penpal.ui.home

import okhttp3.MediaType.Companion.toMediaType
import okhttp3.ResponseBody.Companion.toResponseBody
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import retrofit2.HttpException
import retrofit2.Response
import java.io.IOException

class HomeRetryLogicTest {

    private fun http(code: Int): HttpException = HttpException(
        Response.error<Any>(code, "{}".toResponseBody("application/json".toMediaType()))
    )

    @Test fun transportFailureCoversIoAndGateway() {
        assertTrue(IOException("reset").isTransportFailure())
        assertTrue(http(502).isTransportFailure())
        assertTrue(http(503).isTransportFailure())
        assertTrue(http(504).isTransportFailure())
        assertFalse(http(401).isTransportFailure())
        assertFalse(http(500).isTransportFailure())
        assertFalse(RuntimeException("x").isTransportFailure())
    }

    @Test fun onlyLatestGenerationSchedulesRetry() {
        assertTrue(shouldScheduleBackgroundRetry(true, 0, 3, 3))
        // Stale in-flight refresh superseded by manual refresh: its
        // failure must not resurrect a background retry.
        assertFalse(shouldScheduleBackgroundRetry(true, 0, 2, 3))
    }

    @Test fun retryCapAndNonTransportDoNotSchedule() {
        assertTrue(shouldScheduleBackgroundRetry(true, 1, 1, 1))
        assertFalse(shouldScheduleBackgroundRetry(true, 2, 1, 1))
        assertFalse(shouldScheduleBackgroundRetry(false, 0, 1, 1))
    }
}
