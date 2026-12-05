package app.zenptt

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class V5CaptureTraceTest {
    @Test fun packetHashKeepsLiteralSha256ForEmptyAsciiAndAllByteValues() {
        assertEquals("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            V5CaptureTrace.packetHash(byteArrayOf()))
        assertEquals("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            V5CaptureTrace.packetHash("abc".toByteArray(Charsets.US_ASCII)))
        assertEquals("40aff2e9d2d8922e47afd4648e6967497158785fbd1da870e7110266bf944880",
            V5CaptureTrace.packetHash(ByteArray(256) { it.toByte() }))
    }

    @Test fun disabledObserverDoesNotEvaluatePacketMetadata() {
        var evaluated = false
        V5CaptureTrace.emit("disabled") { evaluated = true; emptyMap() }
        assertFalse(evaluated)
    }

    @Test fun observerKeepsOriginalIdentityAndStopsAtClose() {
        val events = mutableListOf<Map<String, Any>>()
        val token = V5CaptureTrace.install(nowMs = { 42L }) { events.add(it) }
        try {
            V5CaptureTrace.emit("ready") { mapOf("capture_id" to 7L) }
        } finally { token.close() }
        V5CaptureTrace.emit("after_close")
        assertEquals(1, events.size)
        assertEquals(42L, events.single()["elapsed_ms"])
        assertEquals(7L, events.single()["capture_id"])
        assertEquals(1L, events.single()["ordinal"])
    }

    @Test fun observerFailureIsCountedAndDoesNotBreakCapture() {
        val token = V5CaptureTrace.install(nowMs = { 0L }) { error("controlled observer failure") }
        try {
            V5CaptureTrace.emit("ready")
            assertEquals(1L, V5CaptureTrace.droppedEvents())
            assertTrue(runCatching { V5CaptureTrace.install(nowMs = { 0L }) {} }.isFailure)
        } finally { token.close() }
    }
}
