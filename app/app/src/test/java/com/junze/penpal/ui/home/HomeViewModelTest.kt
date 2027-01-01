package com.junze.penpal.ui.home

import com.junze.penpal.R
import com.junze.penpal.data.api.CharacterDto
import com.junze.penpal.data.api.LetterDto
import com.junze.penpal.ui.components.Notice
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.flowOf
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.test.setMain
import kotlinx.coroutines.withContext
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Before
import org.junit.Test
import java.io.IOException

/**
 * Wiring tests for Home background-retry: fake data source +
 * virtual time. Covers scheduling on transport failure, manual
 * refresh cancelling a pending retry (and clearing the retrying
 * copy at attempt start), a superseded round's late failure not
 * resurrecting a retry, success clearing the retrying copy, and
 * the retry cap replacing it with the real error.
 */
@OptIn(ExperimentalCoroutinesApi::class)
class HomeViewModelTest {

    private val retrying = Notice(R.string.home_network_retrying)

    private class FakeHomeDataSource : HomeDataSource {
        override val characters: Flow<List<CharacterDto>> = flowOf(emptyList())
        override val letters: Flow<List<LetterDto>> = flowOf(emptyList())
        override val drafts: Flow<Map<String, String>> = flowOf(emptyMap())
        override val accountEmail: Flow<String?> = flowOf(null)
        override val emailVerified: Flow<Boolean> = flowOf(false)
        override val verifyBannerDismissedFor: Flow<String?> = flowOf(null)
        override val displayName: Flow<String?> = flowOf(null)

        var charactersCalls = 0
        var lettersCalls = 0
        var charactersBehavior: suspend () -> Result<Unit> = { Result.success(Unit) }
        var lettersBehavior: suspend () -> Result<Unit> = { Result.success(Unit) }

        override suspend fun saveVerifyBannerDismissedFor(email: String) = Unit
        override suspend fun dailyLogin(): Result<Unit> = Result.success(Unit)
        override suspend fun refreshPoints(): Result<Unit> = Result.success(Unit)
        override suspend fun processDue(): Result<Unit> = Result.success(Unit)
        override suspend fun refreshCharacters(): Result<Unit> {
            charactersCalls++
            return charactersBehavior()
        }
        override suspend fun refreshLetters(): Result<Unit> {
            lettersCalls++
            return lettersBehavior()
        }
    }

    @Before fun setUp() {
        Dispatchers.setMain(StandardTestDispatcher())
    }

    @After fun tearDown() {
        Dispatchers.resetMain()
    }

    @Test fun transportFailureSchedulesRetryAndSuccessClearsRetryingCopy() = runTest {
        Dispatchers.setMain(StandardTestDispatcher(testScheduler))
        val fake = FakeHomeDataSource()
        var fail = true
        fake.lettersBehavior = {
            if (fail) Result.failure(IOException("reset")) else Result.success(Unit)
        }
        val vm = HomeViewModel(fake)

        vm.refresh()
        runCurrent()
        assertEquals(1, fake.lettersCalls)
        assertEquals(retrying, vm.notice.value)
        assertEquals(retrying, vm.lettersError.value)

        // Not yet: the quiet retry waits the full 5s.
        advanceTimeBy(4_999)
        runCurrent()
        assertEquals(1, fake.lettersCalls)

        fail = false
        advanceTimeBy(1)
        runCurrent()
        assertEquals(2, fake.lettersCalls)
        // Success must not leave the stale "retrying" copy behind.
        assertNull(vm.notice.value)
        assertNull(vm.lettersError.value)
    }

    @Test fun manualRefreshCancelsPendingRetryAndClearsCopyAtStart() = runTest {
        Dispatchers.setMain(StandardTestDispatcher(testScheduler))
        val fake = FakeHomeDataSource()
        fake.lettersBehavior = { Result.failure(IOException("reset")) }
        val vm = HomeViewModel(fake)
        vm.refresh()
        runCurrent()
        assertEquals(retrying, vm.notice.value)

        // Manual refresh while the background retry is pending:
        // the pending retry is cancelled, the retrying copy is
        // cleared as soon as the new attempt starts (even while
        // it is still in flight), and no extra round fires later.
        val gate = CompletableDeferred<Result<Unit>>()
        fake.lettersBehavior = { gate.await() }
        vm.refresh()
        runCurrent()
        assertEquals(2, fake.lettersCalls)
        assertNull(vm.notice.value)
        assertNull(vm.lettersError.value)

        gate.complete(Result.success(Unit))
        runCurrent()
        advanceTimeBy(60_000)
        runCurrent()
        assertEquals(2, fake.lettersCalls)
        assertNull(vm.notice.value)
    }

    @Test fun supersededRoundLateFailureDoesNotResurrectRetry() = runTest {
        Dispatchers.setMain(StandardTestDispatcher(testScheduler))
        val fake = FakeHomeDataSource()
        // First round hangs, then returns a transport failure even
        // after being cancelled — mimics the repository swallowing
        // CancellationException into Result.failure.
        val gate = CompletableDeferred<Result<Unit>>()
        var first = true
        fake.lettersBehavior = {
            if (first) {
                first = false
                withContext(NonCancellable) { gate.await() }
            } else {
                Result.success(Unit)
            }
        }
        val vm = HomeViewModel(fake)
        vm.refresh()
        runCurrent()
        assertEquals(1, fake.lettersCalls)

        // Manual refresh supersedes the in-flight round and succeeds.
        vm.refresh()
        runCurrent()
        assertEquals(2, fake.lettersCalls)
        assertNull(vm.notice.value)

        // The old round finally fails: generation guard must stop
        // it scheduling a background retry or overwriting state.
        gate.complete(Result.failure(IOException("late reset")))
        runCurrent()
        advanceTimeBy(60_000)
        runCurrent()
        assertEquals(2, fake.lettersCalls)
        assertNull(vm.notice.value)
        assertNull(vm.lettersError.value)
    }

    @Test fun retryCapReplacesRetryingCopyWithRealError() = runTest {
        Dispatchers.setMain(StandardTestDispatcher(testScheduler))
        val fake = FakeHomeDataSource()
        fake.lettersBehavior = { Result.failure(IOException("reset")) }
        val vm = HomeViewModel(fake)

        vm.refresh()
        runCurrent()
        assertEquals(retrying, vm.notice.value)

        advanceTimeBy(5_000)
        runCurrent()
        assertEquals(2, fake.lettersCalls)
        assertEquals(retrying, vm.notice.value)

        advanceTimeBy(15_000)
        runCurrent()
        assertEquals(3, fake.lettersCalls)
        // Budget exhausted: nothing is retrying any more, so the
        // copy must be the real error, not "retrying".
        assertNotEquals(retrying, vm.notice.value)
        assertNotEquals(retrying, vm.lettersError.value)

        advanceTimeBy(60_000)
        runCurrent()
        assertEquals(3, fake.lettersCalls)
    }

    @Test fun charactersTransportFailureAlsoSchedulesRetry() = runTest {
        Dispatchers.setMain(StandardTestDispatcher(testScheduler))
        val fake = FakeHomeDataSource()
        var fail = true
        fake.charactersBehavior = {
            if (fail) Result.failure(IOException("reset")) else Result.success(Unit)
        }
        val vm = HomeViewModel(fake)
        vm.refresh()
        runCurrent()
        assertEquals(retrying, vm.notice.value)

        fail = false
        advanceTimeBy(5_000)
        runCurrent()
        assertEquals(2, fake.charactersCalls)
        assertNull(vm.notice.value)
    }
}
