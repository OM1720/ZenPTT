// Checks bounded reliability events, latency metrics, loss accounting, and diagnostic resets.
package app.zenptt

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class DiagnosticsTest {
    @Test
    fun measuresRttGrantAndSequenceGaps() {
        var now = 100L
        val diagnostics = Diagnostics { now }
        diagnostics.pttPressed(acceptedPress())
        diagnostics.pttRequested()
        now = 105
        diagnostics.captureStarted()
        now = 125
        diagnostics.pongReceived(100L)
        diagnostics.pttGranted()
        now = 135
        diagnostics.audioSent()
        diagnostics.outgoingAudioQueue(100, false)
        diagnostics.outgoingAudioQueue(200, true)
        diagnostics.outgoingAudioQueue(250, true)
        diagnostics.outgoingAudioQueue(50, false)
        diagnostics.outgoingAudioQueue(300, true)
        diagnostics.audioFrame(0, 10)
        diagnostics.audioFrame(0, 12)
        diagnostics.audioFrame(1, 0)
        diagnostics.pttDenied("invalid_state")

        assertEquals(25L, diagnostics.lastRttMs)
        assertEquals(25L, diagnostics.lastPttGrantMs)
        assertEquals(1L, diagnostics.sequenceGaps)
        assertEquals(5L, diagnostics.lastCaptureStartMs)
        assertEquals(10L, diagnostics.lastFirstAudioMs)
        assertEquals(300L, diagnostics.maxOutgoingQueueBytes)
        assertEquals(2L, diagnostics.outgoingBacklogEvents)
        assertEquals("invalid_state", diagnostics.lastPttDenial)

        diagnostics.pttRequested()
        diagnostics.pttGranted()

        assertEquals(null, diagnostics.lastPttDenial)
    }

    @Test
    fun exposesRecentGapsAndResetsThemPerTransmission() {
        val diagnostics = Diagnostics { 0L }
        diagnostics.audioFrame(0, 10)
        diagnostics.audioFrame(0, 13)

        assertEquals(2L, diagnostics.sequenceGaps)
        assertEquals(2L, diagnostics.linkMetrics().recentSequenceGaps)

        diagnostics.audioFrame(1, 0)

        assertEquals(2L, diagnostics.sequenceGaps)
        assertEquals(0L, diagnostics.linkMetrics().recentSequenceGaps)
    }

    @Test
    fun playbackLossUsesItsExactRangeAndSwitchesOnlyWhenPlaybackAdvances() {
        val diagnostics = Diagnostics { 0L }
        diagnostics.audioFrame(4, 7)
        diagnostics.audioLoss(4, 10, 3)

        assertEquals(3L, diagnostics.sequenceGaps)
        assertEquals(3L, diagnostics.linkMetrics().recentSequenceGaps)

        diagnostics.audioFrame(4, 13)
        diagnostics.audioLoss(4, 0xffff_ffffL - 1, 2)

        assertEquals(5L, diagnostics.sequenceGaps)
        assertEquals(5L, diagnostics.linkMetrics().recentSequenceGaps)

        diagnostics.audioFrame(5, 0)
        diagnostics.audioLoss(5, 4, 1)

        assertEquals(6L, diagnostics.sequenceGaps)
        assertEquals(1L, diagnostics.linkMetrics().recentSequenceGaps)
    }



    @Test
    fun ignoredPressDoesNotShiftPendingCaptureMeasurement() {
        var now = 100L
        val diagnostics = Diagnostics { now }

        diagnostics.pttPressed(acceptedPress())
        now = 102L
        diagnostics.pttPressed(ignoredPress(SessionStatus.Requesting))
        now = 105L
        diagnostics.captureStarted()

        assertEquals(5L, diagnostics.lastCaptureStartMs)
    }

    @Test
    fun ignoredPressPreservesLastCompletedLatencyMetrics() {
        var now = 0L
        val diagnostics = Diagnostics { now }
        diagnostics.pttPressed(acceptedPress())
        now = 5L
        diagnostics.captureStarted()
        now = 10L
        diagnostics.pttGranted()
        now = 15L
        diagnostics.audioSent()

        now = 20L
        diagnostics.pttPressed(ignoredPress())

        assertEquals(5L, diagnostics.lastCaptureStartMs)
        assertEquals(5L, diagnostics.lastFirstAudioMs)
    }




    private fun acceptedPress() = PttPressResult(
        before = SessionStatus.Ready,
        after = SessionStatus.Requesting,
        actions = listOf(PttAction.StartCapture, PttAction.Request("request-1")),
    )

    private fun ignoredPress(status: SessionStatus = SessionStatus.PlayingEcho) = PttPressResult(
        before = status,
        after = status,
        actions = emptyList(),
    )
}
