// Controlled policy checks complement the independent raw catalog.
package app.zenptt
import org.junit.Assert.*
import org.junit.Test
class ControlProtocolContractTest {
    @Test fun thirtySecondWindowKeepsOneSecondAndroidCadence() {
        val policy = AudioPolicy.Default.copy(resumeWindowMs = 30_000)
        val heartbeat = HeartbeatState()
        assertEquals(10_000L, policy.pongTimeoutMs)
        val first = checkNotNull(heartbeat.nextPing(0, policy))
        assertEquals(10_001L, heartbeat.delayUntilCheck(0, policy))
        assertEquals(1, heartbeat.pendingCount)
        assertNull(heartbeat.nextPing(1, policy))
        assertEquals(PongResult.Valid, heartbeat.pong(ControlEvent.Pong(first.first, 0, 1, 1), 2, policy))
        assertEquals(998L, heartbeat.delayUntilCheck(2, policy))
        assertNull(heartbeat.nextPing(999, policy))
        assertNotNull(heartbeat.nextPing(1_000, policy))
        assertFalse(heartbeat.expired(11_000, policy))
        assertTrue(heartbeat.expired(11_001, policy))
        assertEquals(1_000L, policy.copy(resumeWindowMs = 6_000).pingIntervalMs)
        assertEquals(5_001L, policy.copy(resumeWindowMs = 30_001).pingIntervalMs)
    }

    @Test fun sixIndependentDefaultsAndDerivedBoundaries() {
        val p = AudioPolicy.Default
        assertEquals(AudioPolicy(5000, 3, 3000, 3000, 60000, 3000), p)
        assertEquals(40L, p.groupWaitMs); assertEquals(3000L, p.maxFrames)
        assertEquals(500L, p.pingIntervalMs); assertEquals(1000L, p.pongTimeoutMs)
        assertEquals(0L, p.copy(groupFrames = 1).groupWaitMs)
        assertEquals(5001L, p.copy(audioLifetimeMs = 5001).audioLifetimeMs)
        assertEquals(1L, p.copy(maxBurstMs = 20).maxFrames)
        assertThrows(IllegalArgumentException::class.java) { p.copy(groupFrames = 51) }
        assertThrows(IllegalArgumentException::class.java) { p.copy(maxBurstMs = 21) }
        assertThrows(IllegalArgumentException::class.java) { p.copy(audioLifetimeMs = 40) }
    }
}
