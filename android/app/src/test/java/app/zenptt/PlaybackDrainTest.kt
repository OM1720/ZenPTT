// Checks playback write budgets, underrun diagnostics, and bounded drain completion.
// Uses supplied playback heads and clocks to cover cancellation and exactly-once callbacks.
package app.zenptt

import java.util.concurrent.CancellationException
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

class PlaybackDrainTest {
    @Test
    fun stalledDeviceHeadCannotKeepTransferredCustodyForeverOrGainCredit() {
        val ledger = PlaybackConsumptionLedger()
        var consumed = 0
        val lost = mutableListOf<String>()
        ledger.submitted(960, { consumed++ }, lost::add)
        assertEquals(0L, ledger.observePlaybackHead(0, 960, observedAtMs = 100))
        assertEquals(0L, ledger.observePlaybackHead(0, 1920, observedAtMs = 5_099))
        assertThrows(IllegalStateException::class.java) { ledger.observePlaybackHead(0, 1920, observedAtMs = 5_100) }
        assertThrows(IllegalStateException::class.java) { ledger.observePlaybackHead(1920, 1920, observedAtMs = 5_101) }
        assertEquals(0, consumed)
        ledger.fail("rendering_failure")
        assertEquals(listOf("rendering_failure"), lost)
    }

    @Test
    fun onlyActualHeadProgressRenewsTheActiveDeviceWaitAndIdleResetsIt() {
        val ledger = PlaybackConsumptionLedger()
        assertEquals(0L, ledger.observePlaybackHead(0, 960, observedAtMs = 100))
        assertEquals(480L, ledger.observePlaybackHead(480, 960, observedAtMs = 5_099))
        assertEquals(960L, ledger.observePlaybackHead(960, 960, observedAtMs = 9_999))
        assertEquals(960L, ledger.observePlaybackHead(960, 960, observedAtMs = 100_000))
        assertEquals(960L, ledger.observePlaybackHead(960, 1920, observedAtMs = 200_000))
        assertEquals(1920L, ledger.observePlaybackHead(1920, 1920, observedAtMs = 204_999))
    }
    @Test
    fun failedDrainHasOneSeparateReleaseOutcomeWithoutSuccessfulConsumption() {
        val completion = PlaybackDrainCompletion()
        assertThrows(IllegalStateException::class.java) {
            runBlocking { completion.await { error("controlled output failure") } }
        }
        var success = 0
        var failed = 0
        completion.completeAfterRelease { success++ }
        completion.failAfterRelease { failed++ }
        completion.failAfterRelease { failed++ }
        completion.completeAfterRelease { success++ }
        assertEquals(0, success)
        assertEquals(1, failed)
    }
    @Test
    fun wrappedDeviceHeadKeepsCreditsUntilItsActualNormalizedBoundary() {
        val ledger = PlaybackConsumptionLedger()
        val boundary = 0x1_0000_0000L + 960
        var consumed = 0
        ledger.submitted(boundary, { consumed++ }, {})
        assertEquals(0xffff_ffffL, ledger.observePlaybackHead(-1, boundary))
        val afterWrap = ledger.observePlaybackHead(0, boundary)
        ledger.advance(afterWrap)
        assertEquals(960L, playbackWritableFrames(boundary, afterWrap, 4800, 960))
        assertEquals(0, consumed)
        assertEquals(boundary - 1, ledger.observePlaybackHead(959, boundary))
        ledger.advance(ledger.observePlaybackHead(960, boundary))
        assertEquals(1, consumed)
        val signed = PlaybackConsumptionLedger()
        assertEquals(0x7fff_ffffL, signed.observePlaybackHead(Int.MAX_VALUE, 0x8000_0001L))
        assertEquals(0x8000_0000L, signed.observePlaybackHead(Int.MIN_VALUE, 0x8000_0001L))
    }

    @Test
    fun resetStoppedOrImpossibleDeviceHeadNeverCertifiesConsumption() {
        for (fault in listOf("reset", "stopped", "ahead")) {
            val ledger = PlaybackConsumptionLedger()
            var consumed = 0
            val lost = mutableListOf<String>()
            ledger.submitted(200, { consumed++ }, lost::add)
            assertEquals(100L, ledger.observePlaybackHead(100, 200))
            assertThrows(IllegalStateException::class.java) {
                ledger.observePlaybackHead(if (fault == "reset") 50 else if (fault == "ahead") 201 else 100,
                    200, playing = fault != "stopped")
            }
            assertThrows(IllegalStateException::class.java) { ledger.observePlaybackHead(200, 200) }
            assertEquals(0, consumed)
            ledger.fail("rendering_failure")
            assertEquals(listOf("rendering_failure"), lost)
        }
    }
    @Test
    fun unchangedUnderrunCountDoesNotCreateAnEvent() {
        val diagnostics = PlaybackUnderrunDiagnostics()

        assertNull(diagnostics.observe(0, 4_800, 960, 5, 0, 20))
        assertEquals(0, diagnostics.observedCount)
        assertEquals(0, diagnostics.recordedEvents)
    }

    @Test
    fun underrunDiagnosticsRecordGrowthAndExactTimingContext() {
        val diagnostics = PlaybackUnderrunDiagnostics()

        assertEquals(
            "playback underrun count=1 delta=1 written=4800 head=4800 ahead=0ms " +
                "queued=5 queue_wait=0ms write_gap=27ms",
            diagnostics.observe(1, 4_800, 4_800, 5, 0, 27),
        )
        assertEquals(
            "playback underrun count=4 delta=3 written=9600 head=8640 ahead=20ms " +
                "queued=1 queue_wait=35ms write_gap=41ms",
            diagnostics.observe(4, 9_600, 8_640, 1, 35, 41),
        )
        assertEquals(4, diagnostics.observedCount)
        assertEquals(2, diagnostics.recordedEvents)
    }

    @Test
    fun underrunDiagnosticsStayBoundedButPreserveTheFinalCount() {
        val diagnostics = PlaybackUnderrunDiagnostics(maxEvents = 10)

        repeat(10) { index ->
            assertNotNull(diagnostics.observe(index + 1, 0, 0, 1, 0, 20))
        }
        assertNull(diagnostics.observe(15, 0, 0, 1, 0, 20))
        assertEquals(15, diagnostics.observedCount)
        assertEquals(10, diagnostics.recordedEvents)
    }

    @Test
    fun playbackBufferCoversWriteAheadAndPreservesLargerPlatformMinimum() {
        assertEquals(9_600, playbackBufferSizeBytes(0))
        assertEquals(12_000, playbackBufferSizeBytes(12_000))
    }

    @Test
    fun playbackStartThresholdUsesOneFrameWithinWriteAheadLimit() {
        val threshold = playbackStartThresholdFrames(5_772, 4_352)

        assertEquals(2_176, threshold)
        assertTrue(threshold > 0)
        assertTrue(threshold <= 4_800)
        assertEquals(960, playbackStartThresholdFrames(5_772, 960))
        assertEquals(1_089, playbackStartThresholdFrames(5_772, 2_177))
        assertEquals(480, playbackStartThresholdFrames(480, 4_352))
        assertEquals(4_800, playbackStartThresholdFrames(8_000, 12_000))
        assertThrows(IllegalArgumentException::class.java) { playbackStartThresholdFrames(0, 4_352) }
        assertThrows(IllegalArgumentException::class.java) { playbackStartThresholdFrames(5_772, 0) }
    }

    @Test
    fun writeBudgetCountsTwentyAndEightyMillisecondPcm() {
        val maximum = 4_800L
        var written = 0L
        var head = 0L

        val hiss = playbackWritableFrames(written, head, maximum, requestedFrames = 3_840)
        assertEquals(3_840L, hiss)
        written += hiss
        val frame = playbackWritableFrames(written, head, maximum, requestedFrames = 960)
        assertEquals(960L, frame)
        written += frame
        assertEquals(0L, playbackWritableFrames(written, head, maximum, requestedFrames = 960))

        head += 960
        assertEquals(960L, playbackWritableFrames(written, head, maximum, requestedFrames = 3_840))
        assertTrue(written - head <= maximum)
    }

    @Test
    fun emptyPlaybackCompletesWithoutPolling() = runBlocking {
        var headReads = 0
        var clockReads = 0
        var waits = 0

        val result = waitForPlaybackDrain(
            framesWritten = 0,
            sampleRate = 48_000,
            playbackHeadFrames = { headReads++; 0 },
            nowMs = { clockReads++; 0 },
            wait = { waits++ },
        )

        assertTrue(result.completed)
        assertEquals(0L, result.elapsedMs)
        assertEquals(0, headReads)
        assertEquals(0, clockReads)
        assertEquals(0, waits)
    }

    @Test
    fun advancingHeadCompletesAtOrBeyondWrittenFrames() = runBlocking {
        var now = 0L
        var head = 0L

        val result = waitForPlaybackDrain(
            framesWritten = 250,
            sampleRate = 1_000,
            playbackHeadFrames = { head },
            nowMs = { now },
            wait = { delayMs ->
                now += delayMs
                head += 100
            },
        )

        assertTrue(result.completed)
        assertEquals(300L, result.headFrames)
        assertEquals(30L, result.elapsedMs)
        assertEquals(750L, result.timeoutMs)
    }

    @Test
    fun shortPlaybackUsesMinimumTimeout() = runBlocking {
        var now = 0L

        val result = waitForPlaybackDrain(
            framesWritten = 1,
            sampleRate = 48_000,
            playbackHeadFrames = { 0 },
            nowMs = { now },
            wait = { now += it },
        )

        assertFalse(result.completed)
        assertEquals(500L, result.elapsedMs)
        assertEquals(500L, result.timeoutMs)
    }

    @Test
    fun stalledHeadFallsBackAtFiveSecondCap() = runBlocking {
        var now = 0L

        val result = waitForPlaybackDrain(
            framesWritten = 480_000,
            sampleRate = 48_000,
            playbackHeadFrames = { 12_345 },
            nowMs = { now },
            wait = { now += it },
        )

        assertFalse(result.completed)
        assertEquals(12_345L, result.headFrames)
        assertEquals(5_000L, result.elapsedMs)
        assertEquals(5_000L, result.timeoutMs)
    }

    @Test
    fun cancellationIsNotConvertedToTimeout() {
        assertThrows(CancellationException::class.java) {
            runBlocking {
                waitForPlaybackDrain(
                    framesWritten = 1_000,
                    sampleRate = 48_000,
                    playbackHeadFrames = { 0 },
                    nowMs = { 0 },
                    wait = { throw CancellationException("test") },
                )
            }
        }
    }

    @Test
    fun successfulDrainDeliversCallbackOnceAfterRelease() = runBlocking {
        val completion = PlaybackDrainCompletion()
        var now = 0L
        var head = 0L
        completion.await {
            val result = waitForPlaybackDrain(
                framesWritten = 100,
                sampleRate = 1_000,
                playbackHeadFrames = { head },
                nowMs = { now },
                wait = {
                    now += it
                    head = 100
                },
            )
            assertTrue(result.completed)
        }

        var released = false
        var callbacks = 0
        released = true
        repeat(2) {
            completion.completeAfterRelease {
                assertTrue(released)
                callbacks++
            }
        }

        assertEquals(1, callbacks)
    }

    @Test
    fun emptyDrainDeliversCallbackOnce() = runBlocking {
        val completion = PlaybackDrainCompletion()
        completion.await {
            waitForPlaybackDrain(0, 48_000, { 0 }, { 0 }, {})
        }
        var callbacks = 0

        completion.completeAfterRelease { callbacks++ }
        completion.completeAfterRelease { callbacks++ }

        assertEquals(1, callbacks)
    }

    @Test
    fun timeoutStillDeliversCallbackOnce() = runBlocking {
        val completion = PlaybackDrainCompletion()
        var now = 0L
        completion.await {
            val result = waitForPlaybackDrain(
                framesWritten = 480_000,
                sampleRate = 48_000,
                playbackHeadFrames = { 0 },
                nowMs = { now },
                wait = { now += it },
            )
            assertFalse(result.completed)
        }
        var callbacks = 0

        completion.completeAfterRelease { callbacks++ }
        completion.completeAfterRelease { callbacks++ }

        assertEquals(1, callbacks)
    }

    @Test
    fun cancellationDoesNotAllowCallback() {
        val completion = PlaybackDrainCompletion()
        assertThrows(CancellationException::class.java) {
            runBlocking {
                completion.await { throw CancellationException("test") }
            }
        }
        var callbacks = 0

        completion.completeAfterRelease { callbacks++ }

        assertEquals(0, callbacks)
    }

    @Test
    fun failureDoesNotAllowCallback() {
        val completion = PlaybackDrainCompletion()
        assertThrows(IllegalStateException::class.java) {
            runBlocking {
                completion.await { error("test") }
            }
        }
        var callbacks = 0

        completion.completeAfterRelease { callbacks++ }

        assertEquals(0, callbacks)
    }
}
