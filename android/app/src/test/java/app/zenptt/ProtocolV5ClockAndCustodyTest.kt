// Pure virtual-time and device-head contracts; no Android device is simulated as acceptance.
package app.zenptt
import org.junit.Assert.*
import org.junit.Test
import kotlinx.serialization.json.*
class ProtocolV5ClockAndCustodyTest {
    @Test fun sealedEmptyBurstReleasesOnlyUnusedIdentityReservationWithoutDroppingHeldAudio() {
        val store = IncomingAudioStore()
        val first = "11111111-1111-4111-8111-111111111111"
        val empty = "22222222-2222-4222-8222-222222222222"
        val next = "33333333-3333-4333-8333-333333333333"
        store.initialize("incarnation", 0)
        assertTrue(store.start(first, 0))
        assertEquals(IncomingIngestResult.Accepted, store.ingest(testEnvelope(MediaDirection.Downlink, first, 0, listOf(byteArrayOf(1))), 0))
        assertTrue(store.start(empty, 1))
        assertFalse(store.start(next, 2))
        store.sealed(empty, 0, 0); store.sealed(empty, 0, 0)
        assertTrue(store.start(next, 2))
        assertFalse(store.start("44444444-4444-4444-8444-444444444444", 3))
        assertEquals(1, store.frameCount())
        assertEquals(IncomingIngestResult.Rejected, store.ingest(testEnvelope(MediaDirection.Downlink, first, 0, listOf(byteArrayOf(2))), 0))
    }
    @Test fun sealedBurstRetainsItsFifoBoundaryUntilActualPlaybackBacklogIsEmpty() {
        val store = IncomingAudioStore()
        val burst = "11111111-1111-4111-8111-111111111111"
        store.initialize("incarnation", 0)
        assertTrue(store.start(burst, 0))
        for (sequence in 0 until 6) {
            val packet = byteArrayOf((sequence + 1).toByte())
            val envelope = testEnvelope(MediaDirection.Downlink, burst, sequence.toLong(), listOf(packet))
            assertEquals(IncomingIngestResult.Accepted, store.ingest(envelope, 0))
        }
        store.sealed(burst, 6, 6)
        val held = (0 until 6).map { sequence ->
            val frame = store.poll() as IncomingPoll.Frame
            assertEquals(sequence.toLong(), frame.sequence)
            assertArrayEquals(byteArrayOf((sequence + 1).toByte()), frame.packet)
            assertTrue(store.commit(frame))
            frame
        }
        assertEquals(IncomingPoll.Waiting, store.poll(playbackQueueEmpty = false))
        assertFalse(store.isEmpty())
        assertEquals(6, store.frameCount())
        held.forEachIndexed { index, frame ->
            frame.custody.consumed()
            assertEquals(5 - index, store.frameCount())
        }
        assertTrue(store.commit(store.poll(playbackQueueEmpty = true)))
        assertTrue(store.isEmpty())
        assertEquals(0, store.frameCount())
    }
    @Test fun independentClockTracesIncludeSignedFloorRounding() {
        val cases = v5Fixture("traces.json").jsonArray.map { it.jsonObject }.filter { it["id"]?.jsonPrimitive?.content in setOf("clock_even", "clock_odd", "clock_negative") }
        assertTrue(cases.isNotEmpty())
        cases.forEach { case ->
            val values = case.getValue("setup").jsonObject.getValue("sample").jsonArray.map { it.jsonPrimitive.long }
            val mapping = ClockSample(0, values[0], values[1], values[2], values[3]).mapping(AudioPolicy.Default)
            val expected = case.getValue("expect").jsonObject
            assertEquals(expected.getValue("offset_ms").jsonPrimitive.long, mapping.first)
            assertEquals(expected.getValue("error_ms").jsonPrimitive.long, mapping.second)
        }
        assertEquals(-1L, ClockSample(0, 1, 1, 1, 2).mapping(AudioPolicy.Default).first)
    }
    @Test fun heartbeatRounding() {
        val trace = v5Fixture("traces.json").jsonArray.map { it.jsonObject }.single { it["id"]?.jsonPrimitive?.content == "heartbeat_rounding" }
        val policy = AudioPolicy.Default.copy(resumeWindowMs = trace.getValue("setup").jsonObject.getValue("resume_window_ms").jsonPrimitive.long)
        val expected = trace.getValue("expect").jsonObject
        fun time(key: String) = expected.getValue(key).jsonPrimitive.long
        for (receivePong in listOf(true, false)) {
            val h = HeartbeatState()
            val first = h.nextPing(0, policy)!!
            assertEquals(PongResult.Valid, h.pong(ControlEvent.Pong(first.first, 0, 0, 0), 0, policy))
            val due = time("next_ping_ms")
            assertNull(h.nextPing(due - 1, policy))
            val second = h.nextPing(due, policy)!!
            val boundary = time("last_timely_pong_ms")
            assertFalse(h.expired(boundary, policy))
            if (receivePong) assertEquals(PongResult.Valid, h.pong(ControlEvent.Pong(second.first, due, due, due), boundary, policy))
            else assertTrue(h.expired(time("recover_without_pong_ms"), policy))
        }
    }

    @Test fun heartbeatHasOneOutstandingAndRejectsInvalidClock() {
        val h = HeartbeatState(); val p = AudioPolicy.Default
        assertEquals(0 to 0L, h.nextPing(0, p)); assertNull(h.nextPing(500, p)); assertFalse(h.expired(1000, p)); assertTrue(h.expired(1001, p))
        assertEquals(PongResult.Late, h.pong(ControlEvent.Pong(0, 0, 0, 0), 1001, p))
        assertThrows(IllegalArgumentException::class.java) { h.nextPing(1000, p) }
        assertThrows(IllegalArgumentException::class.java) { ClockSample(0, 0, 0, 0, 3000).mapping(p) }
    }
    @Test fun deviceSubmissionIsNotConsumptionAndLossIsOnceOnly() {
        val ledger = PlaybackConsumptionLedger(); var consumed = 0; val losses = mutableListOf<String>()
        ledger.submitted(960, { consumed++ }, losses::add); ledger.submitted(1920, { consumed++ }, losses::add)
        assertEquals(2, ledger.pending()); assertEquals(0, consumed)
        ledger.advance(959); assertEquals(0, consumed); ledger.advance(960); assertEquals(1, consumed)
        ledger.advance(960); assertEquals(1, consumed); ledger.fail("rendering_failure"); ledger.fail("duplicate")
        assertEquals(listOf("rendering_failure"), losses); assertEquals(1, consumed)
    }
}
