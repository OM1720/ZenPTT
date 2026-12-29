// Checks that diagnostic stages cannot stand in for the strict verified-start boundary.
package app.zenptt

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class CueObservationTest {
    @Test
    fun preparationAndPlayReturnDoNotCountAsVerifiedStarts() {
        val messages = listOf(
            "queued_cue scheduled due=2400",
            "queued_cue dispatched due=2400",
            "indicator preparing type=PttQueued",
            "indicator route_ready type=PttQueued",
            "indicator track_created type=PttQueued",
            "indicator device_selected type=PttQueued",
            "indicator prepared type=PttQueued capacity=1536",
            "indicator play_returned type=PttQueued",
        )
        messages.forEach { message ->
            val observation = requireNotNull(cueObservation(message, 2_400))
            assertEquals(CuePhase.Trace, observation.phase)
            assertEquals(message, observation.detail)
        }
        assertNull(cueObservation("capture started", 2_400))
    }

    @Test
    fun lateVerifiedStartKeepsItsActualTimeInsteadOfTheScheduledBoundary() {
        val event = requireNotNull(cueObservation("indicator started type=PttQueued routed=speaker", 2_727))
        assertEquals(CuePhase.Started, event.phase)
        assertEquals(AudioIndicator.PttQueued, event.indicator)
        assertEquals(2_727L, event.atMs)
        assertTrue(event.atMs !in (2_400L - 200)..(2_400L + 200))
    }

    @Test
    fun failureAndEndRemainDistinctWithFailureDetailsRetained() {
        val failure = requireNotNull(cueObservation("indicator failure type=PttQueued IllegalStateException:route", 100))
        val end = requireNotNull(cueObservation("indicator ended type=PttQueued", 101))
        assertEquals(CuePhase.Failed, failure.phase)
        assertTrue(failure.detail.contains("IllegalStateException:route"))
        assertEquals(CuePhase.Ended, end.phase)
    }
}
