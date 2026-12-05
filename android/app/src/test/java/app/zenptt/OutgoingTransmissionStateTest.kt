package app.zenptt

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class OutgoingTransmissionStateTest {
    @Test fun publicRecheckKeepsInclusiveHAndTurnsExpiredSelectedRangeIntoSkip() {
        for (age in listOf(4999L, 5000L, 5001L)) {
            val state = OutgoingTransmissionState(); state.start(BURST, 0)
            repeat(3) { state.add(BURST, byteArrayOf(it.toByte()), 0) }
            val selected = state.nextRange(40, 1)!!
            assertEquals(age <= 5000, state.rangeStillSendable(selected, age, 1))
            assertEquals(listOf(0L, 0L, 0L), selected.sourceTimestampsMs)
            assertEquals(if (age > 5000) listOf(PendingUplinkSkip(BURST, 3)) else emptyList<PendingUplinkSkip>(), state.pendingSkips(age))
            state.finish(BURST, false, age, 5000)
            if (age > 5000) assertEquals(3L, state.sendableEnds(age, 1).single().finalNextSequence)
        }
    }
    @Test fun serverBusyRetryKeepsLabelAndDoesNotWaitForFreshGroup() {
        val s = OutgoingTransmissionState(); s.start(BURST, 0)
        s.add(BURST, byteArrayOf(1), 0)
        val first = s.nextRange(40, 1)!!; s.markRangeSent(first, 1, 40)
        s.reject(ControlEvent.AudioRejected(BURST, 0, 1, "server_busy"))
        val retry = s.nextRange(41, 1)!!
        assertEquals(first.sourceTimestampsMs, retry.sourceTimestampsMs)
        assertFalse(s.needsFreshFrames(retry))
    }
    @Test
    fun cumulativeAckUpdatesLeaseWithoutChangingFrozenGrant() {
        val state = started()
        repeat(3) { state.add(BURST, byteArrayOf(it.toByte()), 0) }
        state.acknowledge(BURST, 1, 1, 1000, 4000)
        assertEquals(2, state.frameCount())
        state.configure(AudioPolicy.Default, 2, resuming = true)
        assertEquals(1L, state.nextRange(1000, 2)!!.firstSequence)
    }

    @Test
    fun endRetryWaitsForAudioAndKeepsTheOriginalCompletionDeadline() {
        val state = started()
        state.add(BURST, byteArrayOf(1), 0)
        state.finish(BURST, false, 10, 5_000)
        assertTrue(state.sendableEnds(10, 1).isEmpty())
        state.markRangeSent(state.nextRange(10, 1)!!, 1, 10)
        assertEquals(1, state.sendableEnds(10, 1).size)
        state.markEndSent(BURST, 1, 10)
        assertTrue(state.sendableEnds(1_009, 1).isEmpty())
        assertEquals(1, state.sendableEnds(1_010, 1).size)
        state.finish(BURST, false, 1_010, 5_000)
        assertFalse(state.completionExpired(8_010))
        assertTrue(state.completionExpired(8_011))
    }

    @Test
    fun terminalWaitsForCaptureTailAndDetectsShorterServerPrefix() {
        val state = started()
        state.add(BURST, byteArrayOf(1), 0)
        val token = state.pendingEnd(BURST)!!
        state.ended(testEnded(BURST, 0, "sealed", "complete", 1))
        state.ended(testEnded(BURST, 0, "sealed", "expired", 0))
        assertTrue(state.hasTerminal())
        assertNull(state.sealCompleted(BURST, token))
        state.add(BURST, byteArrayOf(2), 20)
        state.finish(BURST, false, 30, 5_000)
        val result = state.sealCompleted(BURST, token)!!
        assertEquals(2L, result.expectedFinal)
        assertEquals(1L, result.event.finalNextSequence)
        assertTrue(result.finalMismatch)
        assertTrue(result.interrupted)
        assertFalse(state.hasPendingCompletion())
        assertEquals(0, state.frameCount())
    }

    @Test
    fun staleStopCallbackCannotCompleteAReplacementBurst() {
        val state = started()
        val stale = state.finish(BURST, false, 0, 5_000)!!
        state.clear()
        state.start(BURST, 20)
        state.finish(BURST, false, 20, 5_000)
        state.ended(testEnded(BURST, 0, "sealed", "complete", 0))
        assertNull(state.takeRelease(BURST, stale))
        assertNull(state.sealCompleted(BURST, stale))
        assertTrue(state.hasPendingCompletion())
    }

    @Test
    fun releaseAndInterruptionAreReportedOnlyOnce() {
        val state = started()
        state.add(BURST, byteArrayOf(1), 0)
        val token = state.finish(BURST, false, 10, 5_000)!!
        val rejection = ControlEvent.AudioRejected(BURST, 0, 1, "invalid_range")
        assertTrue(state.reject(rejection)!!.signalInterruption)
        assertFalse(state.reject(rejection)!!.signalInterruption)
        state.ended(testEnded(BURST, 0, "draining", "released", 1))
        val release = state.takeRelease(BURST, token)!!
        assertTrue(release.interrupted)
        assertFalse(release.signalInterruption)
        assertNull(state.takeRelease(BURST, token))
        state.ended(testEnded(BURST, 0, "sealed", "complete", 1))
        val completion = state.sealCompleted(BURST, token)!!
        assertTrue(completion.interruptionSignaled)
        assertTrue(completion.releaseSignaled)
        assertNull(state.sealCompleted(BURST, token))
    }

    @Test
    fun freshTailWaitsButFinishAndReplayDoNot() {
        val state = started()
        repeat(4) { state.add(BURST, byteArrayOf(it.toByte()), 0) }
        val first = state.nextRange(0, 1)!!
        assertEquals(3, first.packets.size)
        state.markRangeSent(first, 1, 0)
        val tail = state.nextRange(0, 1)!!
        assertTrue(state.needsFreshFrames(tail))
        state.finish(BURST, false, 0, 5_000)
        assertFalse(state.needsFreshFrames(tail))
        state.configure(AudioPolicy.Default, 2, resuming = true)
        val replay = state.nextRange(0, 2)!!
        assertEquals(4, replay.packets.size)
        assertFalse(state.needsFreshFrames(replay))
        assertNotNull(state.pendingEnd(BURST))
    }

    private fun started() = OutgoingTransmissionState().also {
        it.configure(AudioPolicy.Default, 1, resuming = false)
        it.start(BURST, 0)
    }

    private companion object {
        const val BURST = "11111111-1111-4111-8111-111111111111"
    }
}
