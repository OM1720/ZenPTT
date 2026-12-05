// Reads shared test-only resources without implementing a second protocol state machine.
package app.zenptt

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

class ProtocolV5FixtureReaderTest {
    private fun fixture(file: String, id: String): JsonObject {
        val raw = requireNotNull(javaClass.classLoader?.getResourceAsStream(file)).bufferedReader().use { it.readText() }
        return Json.parseToJsonElement(raw).jsonArray.map { it.jsonObject }
            .single { it.getValue("id").jsonPrimitive.content == id }
    }

    @Test
    fun productionControlAndNegativeObservation() {
        val item = fixture("controls.json", "server.burst_started.valid")
        val expected = item.getValue("expected").jsonObject
        val actual = ControlProtocol.parse(item.getValue("raw").jsonPrimitive.content) as ControlEvent.BurstStarted
        assertEquals(expected.getValue("burst_id").jsonPrimitive.content, actual.burstId)
        assertEquals(0L, actual.burstIndex)
        assertThrows(AssertionError::class.java) { assertEquals(1L, actual.burstIndex) }
    }

    @Test
    fun rawBinaryAndTraceMutations() {
        assertTrue(fixture("controls.json", "raw.escaped_duplicate").getValue("raw").jsonPrimitive.content.contains("\\u0069d"))
        val hex = fixture("binary.json", "binary.uplink.literal").getValue("hex").jsonPrimitive.content
        assertEquals("0001020304050607", hex.substring(48, 64))
        assertThrows(AssertionError::class.java) {
            assertEquals("0001020304050607", hex.substring(48, 64).chunked(2).reversed().joinToString(""))
        }
        val expected = fixture("traces.json", "custody_prefix").getValue("expect").jsonObject
        val premature = JsonObject(expected + ("resolved_before_reset" to JsonPrimitive(4)))
        assertThrows(AssertionError::class.java) { assertEquals(expected, premature) }
    }
}
