// Checks idle sleep, activity wake-up, and grant-tone selection using a controlled clock.
package app.zenptt

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class AudioPowerSaveStateTest {
    @Test
    fun pttAndIncomingAudioResetIdleTimeout() {
        var now = 0L
        val state = AudioPowerSaveState { now }
        assertFalse(state.canPrepareIncoming(1_000))
        state.setActive(true)
        assertTrue(state.canPrepareIncoming(1_000))

        now = 900
        val remaining = state.remainingUntilSleep(1_000)
        assertTrue(state.canPrepareIncoming(1_000))
        assertEquals(remaining, state.remainingUntilSleep(1_000))
        assertFalse(state.tryEnterSleep(1_000, audioBusy = false))
        state.activity(1_000, doubleToneOnWake = true)
        now = 1_800
        assertFalse(state.tryEnterSleep(1_000, audioBusy = false))
        state.activity(1_000, doubleToneOnWake = false)
        now = 2_800
        assertFalse(state.canPrepareIncoming(1_000))
        assertTrue(state.tryEnterSleep(1_000, audioBusy = false))
        assertFalse(state.canPrepareIncoming(1_000))
        state.setActive(false)
        assertFalse(state.canPrepareIncoming(1_000))
    }

    @Test
    fun activeCaptureOrPlaybackPreventsSleep() {
        var now = 0L
        val state = AudioPowerSaveState { now }
        state.setActive(true)
        now = 1_000

        assertFalse(state.tryEnterSleep(500, audioBusy = true))
        assertTrue(state.tryEnterSleep(500, audioBusy = false))
    }

    @Test
    fun pttWakeUsesTwoTonesThenReturnsToOne() {
        var now = 0L
        val state = AudioPowerSaveState { now }
        state.setActive(true)
        now = 1_000
        assertTrue(state.tryEnterSleep(500, audioBusy = false))

        assertTrue(state.activity(500, doubleToneOnWake = true))
        assertEquals(2, state.consumeGrantToneCount())
        assertEquals(1, state.consumeGrantToneCount())
    }

    @Test
    fun incomingWakeAndReleaseNeverLeaveDoubleTonePending() {
        var now = 0L
        val state = AudioPowerSaveState { now }
        state.setActive(true)
        now = 1_000
        state.tryEnterSleep(500, audioBusy = false)

        assertTrue(state.activity(500, doubleToneOnWake = false))
        assertEquals(1, state.consumeGrantToneCount())

        now = 2_000
        state.tryEnterSleep(500, audioBusy = false)
        state.activity(500, doubleToneOnWake = true)
        state.clearDoubleTone()
        assertEquals(1, state.consumeGrantToneCount())
    }

    @Test
    fun pttDetectsExpiredIdleWhenMonitorWasSuspended() {
        var now = 0L
        val state = AudioPowerSaveState { now }
        state.setActive(true)
        now = 1_000

        assertFalse(state.isSleeping())
        assertFalse(state.canPrepareIncoming(500))
        assertTrue(state.activity(500, doubleToneOnWake = true))
        assertTrue(state.canPrepareIncoming(500))
        assertEquals(2, state.consumeGrantToneCount())
        assertFalse(state.isSleeping())
    }

    @Test
    fun pttBeforeIdleTimeoutStaysAwakeWithOneTone() {
        var now = 0L
        val state = AudioPowerSaveState { now }
        state.setActive(true)
        now = 499

        assertFalse(state.activity(500, doubleToneOnWake = true))
        assertEquals(1, state.consumeGrantToneCount())
    }
}
