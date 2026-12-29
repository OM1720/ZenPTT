package app.zenptt

import kotlinx.serialization.json.*
import org.junit.Assert.assertEquals
import org.junit.Test

class ProtocolV5OperationBoundaryTest {
    @Test fun newBurstMappingDoesNotRebaseRetainedIdentity() {
        val trace = v5Fixture("traces.json").jsonArray.map { it.jsonObject }.single { it.getValue("id").jsonPrimitive.content == "new_burst_mapping" }
        val expected = trace.getValue("expect").jsonObject
        val old = OutgoingBurst("00112233-4455-6677-8899-aabbccddeeff", 1000,
            grant = ControlEvent.PttGranted("1", "00112233-4455-6677-8899-aabbccddeeff", 0, 800, 3800, 60800, -200, 1))
        old.add(byteArrayOf(1), 1040); old.finish()
        val fresh = OutgoingBurst("11111111-1111-4111-8111-111111111111", 1140,
            grant = ControlEvent.PttGranted("2", "11111111-1111-4111-8111-111111111111", 1, 1240, 4240, 61240, 100, 1))
        fresh.add(byteArrayOf(2), 1140)
        assertEquals(expected.getValue("new_label").jsonPrimitive.long, fresh.rangeForGeneration(2).single().sourceTimestampMs)
        assertEquals(expected.getValue("old_label").jsonPrimitive.long, old.rangeForGeneration(2).single().sourceTimestampMs)
    }
}
