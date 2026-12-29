// Checks frame capacity and generation accounting so old cleanup cannot erase a new burst.
package app.zenptt

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlinx.coroutines.async
import kotlinx.coroutines.launch
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.runCurrent

class PlaybackQueueStateTest {
    @OptIn(kotlinx.coroutines.ExperimentalCoroutinesApi::class)
    @Test fun pollDeadlineCannotEraseAnAcceptedQueueElementBeforeOwnershipTransfer() = kotlinx.coroutines.test.runTest {
        val queue = kotlinx.coroutines.channels.Channel<Int>(1)
        val owned = mutableListOf<Int>()
        val poll = async { takePlaybackEvent(queue, owned::add) }
        runCurrent()
        advanceTimeBy(10)
        assertTrue(queue.trySend(7).isSuccess)
        runCurrent()
        val returned = poll.await()
        val retained = queue.tryReceive().getOrNull()
        assertEquals(listOf(7), listOfNotNull(returned, retained))
        assertEquals(if (returned == null) emptyList<Int>() else listOf(7), owned)
    }

    @OptIn(kotlinx.coroutines.ExperimentalCoroutinesApi::class)
    @Test fun cancelledPollKeepsExactlyOneQueueOrCleanupOwnerAndCannotRenderTheFrame() = kotlinx.coroutines.test.runTest {
        val queue = kotlinx.coroutines.channels.Channel<Int>(1)
        var owned: Int? = null
        var rendered = false
        var cleanupLoss = 0
        val poll = launch {
            try {
                takePlaybackEvent(queue) { owned = it }?.let { rendered = true; owned = null }
            } finally {
                if (owned != null) { assertEquals(7, owned); cleanupLoss++; owned = null }
            }
        }
        runCurrent()
        assertTrue(queue.trySend(7).isSuccess)
        poll.cancel()
        runCurrent(); advanceTimeBy(10); runCurrent()
        assertTrue(poll.isCompleted)
        assertFalse(rendered)
        val retained = queue.tryReceive().getOrNull()
        if (retained != null) assertEquals(7, retained)
        assertEquals(1, cleanupLoss + if (retained == null) 0 else 1)
    }

    @OptIn(kotlinx.coroutines.ExperimentalCoroutinesApi::class)
    @Test fun cancelledEmptyPollTerminatesWithinTheExistingTenMillisecondInterval() = kotlinx.coroutines.test.runTest {
        val queue = kotlinx.coroutines.channels.Channel<Int>(1)
        val poll = launch { takePlaybackEvent(queue) { error("Empty poll acquired a frame") } }
        runCurrent(); poll.cancel(); runCurrent()
        advanceTimeBy(10); runCurrent()
        assertTrue(poll.isCompleted)
        assertTrue(queue.tryReceive().isFailure)
    }

    @Test
    fun failureBeforeEndSurvivesEmptyQueueAndDoesNotPoisonNextGeneration() {
        val state = PlaybackQueueState(2)
        val failed = state.transmissionStarted()
        state.reserveFrame()
        state.frameConsumed(failed)
        state.transmissionFailed()
        assertFalse(state.hasQueuedFrames())
        assertEquals(failed, state.transmissionEnded())
        assertTrue(state.failed(failed))
        val next = state.transmissionStarted()
        assertFalse(state.failed(next))
    }

    @Test
    fun endDoesNotReleaseUnconsumedFrames() {
        val state = PlaybackQueueState(1500)
        val generation = state.transmissionStarted()
        repeat(121) { assertEquals(generation, state.reserveFrame()) }
        repeat(120) { state.frameConsumed(generation) }

        assertEquals(generation, state.transmissionEnded())
        org.junit.Assert.assertThrows(IllegalStateException::class.java) { state.generationFinished(generation) }
        state.frameConsumed(generation)
        state.generationFinished(generation)

        assertEquals(0, state.snapshot().queuedFrames)
        assertEquals(121, state.snapshot().maxQueuedFrames)
        assertFalse(state.hasQueuedFrames())
    }

    @Test
    fun finishingOldGenerationPreservesNextTransmission() {
        val state = PlaybackQueueState(10)
        val oldGeneration = state.transmissionStarted()
        assertEquals(oldGeneration, state.reserveFrame())
        state.transmissionEnded()
        val newGeneration = state.transmissionStarted()
        assertEquals(newGeneration, state.reserveFrame())

        state.frameConsumed(oldGeneration)
        state.generationFinished(oldGeneration)

        assertTrue(state.hasQueuedFrames())
        assertEquals(1, state.snapshot().queuedFrames)
        state.frameConsumed(newGeneration)
        assertFalse(state.hasQueuedFrames())
    }

    @Test
    fun framesAfterEndAreRejectedUntilNextStart() {
        val state = PlaybackQueueState(2)
        state.transmissionStarted()
        state.transmissionEnded()

        assertNull(state.reserveFrame())

        val generation = state.transmissionStarted()
        assertEquals(generation, state.reserveFrame())
    }

    @Test
    fun capacityIsSharedAcrossGenerations() {
        val state = PlaybackQueueState(2)
        val oldGeneration = state.transmissionStarted()
        assertEquals(oldGeneration, state.reserveFrame())
        state.transmissionEnded()
        val newGeneration = state.transmissionStarted()
        assertEquals(newGeneration, state.reserveFrame())

        assertNull(state.reserveFrame())
    }
}
