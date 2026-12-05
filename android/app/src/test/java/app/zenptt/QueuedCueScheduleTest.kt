// Checks absolute queued-cue boundaries, restart, and skipped delays with controlled times.
package app.zenptt

import org.junit.Assert.assertEquals
import org.junit.Test

class QueuedCueScheduleTest {
    @Test
    fun advancingClockCannotSkipOrRepeatTheReservedInitialBoundary() {
        val schedule = QueuedCueSchedule()
        schedule.start(10_000)

        assertEquals(10_000L, schedule.nextBoundary(10_001))
        assertEquals(10_800L, schedule.nextBoundary(10_500))
        assertEquals(13_200L, schedule.nextBoundary(12_550))
    }

    @Test
    fun restartReservesANewInitialBoundary() {
        val schedule = QueuedCueSchedule()
        schedule.start(0)
        assertEquals(0L, schedule.nextBoundary(1))
        schedule.start(10_000)
        assertEquals(10_000L, schedule.nextBoundary(10_001))
        assertEquals(10_800L, schedule.nextBoundary(10_002))
    }

    @Test
    fun fiveSecondQueueUsesSevenAbsoluteBoundaries() {
        val schedule = QueuedCueSchedule()
        schedule.start(0)

        val audible = generateSequence { schedule.nextBoundary(0) }
            .takeWhile { it < 5_000 }
            .toList()

        assertEquals(listOf(0L, 800L, 1_600L, 2_400L, 3_200L, 4_000L, 4_800L), audible)
    }

    @Test
    fun missedBoundariesAreSkippedInsteadOfAccumulated() {
        val schedule = QueuedCueSchedule()
        schedule.start(0)

        assertEquals(0L, schedule.nextBoundary(0))
        assertEquals(3_200L, schedule.nextBoundary(2_550))
        assertEquals(4_000L, schedule.nextBoundary(3_201))
    }

    @Test
    fun delayedFourthTapDoesNotShiftTheFollowingAbsoluteBoundary() {
        val schedule = QueuedCueSchedule()
        schedule.start(0)
        assertEquals(0L, schedule.nextBoundary(0))
        assertEquals(800L, schedule.nextBoundary(100))
        assertEquals(1_600L, schedule.nextBoundary(900))
        assertEquals(2_400L, schedule.nextBoundary(1_700))
        // Retained failure: the fourth verified start arrived at 2727 ms.
        assertEquals(3_200L, schedule.nextBoundary(2_727))
        assertEquals(4_000L, schedule.nextBoundary(3_300))
    }
}
