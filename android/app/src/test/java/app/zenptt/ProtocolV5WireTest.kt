// Independent corpus adapters; expected bytes and fields never come from a production encoder.
package app.zenptt

import java.math.BigDecimal
import kotlinx.serialization.json.*
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.junit.runners.Parameterized

internal fun v5Fixture(name: String): JsonElement = Json.parseToJsonElement(
    requireNotNull(ProtocolV5FixtureReaderTest::class.java.classLoader?.getResourceAsStream(name)).bufferedReader().use { it.readText() },
)
internal fun String.hexBytes(): ByteArray = chunked(2).map { it.toInt(16).toByte() }.toByteArray()
private fun normalize(element: JsonElement): JsonElement = when (element) {
    is JsonObject -> JsonObject(element.mapValues { normalize(it.value) })
    is JsonArray -> JsonArray(element.map(::normalize))
    is JsonPrimitive -> if (element.isString || element == JsonNull || element.content in setOf("true", "false")) element
        else JsonPrimitive(BigDecimal(element.content).longValueExact())
}

@RunWith(Parameterized::class)
class ProtocolV5WireTest(private val id: String, private val kind: String, private val case: JsonObject) {
    @Test fun conformsToIndependentVector() {
        if (kind == "control") {
            val raw = case.getValue("raw").jsonPrimitive.content
            val client = case.getValue("direction").jsonPrimitive.content == "client"
            if (!case.getValue("accept").jsonPrimitive.boolean) {
                assertThrows(id, Exception::class.java) { ControlProtocol.validateRaw(raw, client) }
            } else {
                val v = case.getValue("expected").jsonObject
                fun str(key: String) = v.getValue(key).jsonPrimitive.content
                fun num(key: String) = BigDecimal(str(key)).longValueExact()
                assertEquals(id, normalize(v), normalize(ControlProtocol.validateRaw(raw, client)))
                if (!client) {
                    val event = ControlProtocol.parse(raw)
                    if (id == "server.ptt_granted.valid") {
                        assertEquals(id, ControlEvent.PttGranted(
                            requestId = str("request_seq"),
                            burstId = str("burst_id"),
                            burstIndex = num("burst_index"),
                            grantedAtMs = num("granted_at_ms"),
                            leaseExpiresAtMs = num("lease_expires_at_ms"),
                            burstDeadlineMs = num("burst_deadline_ms"),
                            clockOffsetMs = num("clock_offset_ms"),
                            clockErrorMs = num("clock_error_ms"),
                        ), event)
                    }
                } else {
                    val serialized = when (str("type")) {
                        "join" -> ControlProtocol.join(str("channel"))
                        "join_echo" -> ControlProtocol.joinEcho()
                        "resume" -> ControlProtocol.resume(str("resume_token"), num("generation").toInt())
                        "listen" -> ControlProtocol.listen(num("burst_index"), num("next_sequence"))
                        "ptt_request" -> v.getValue("clock_sample").jsonObject.let { sample ->
                            ControlProtocol.pttRequest(num("request_seq").toString(), sample.getValue("id").jsonPrimitive.int, sample.getValue("client_receive_ms").jsonPrimitive.long)
                        }
                        "ptt_cancel" -> ControlProtocol.pttCancel(num("request_seq").toString())
                        "uplink_skip" -> ControlProtocol.uplinkSkip(str("burst_id"), num("next_sequence"))
                        "burst_end" -> ControlProtocol.burstEnd(str("burst_id"), num("final_next_sequence"))
                        "ping" -> ControlProtocol.ping(num("id").toInt(), num("client_send_ms"))
                        "disconnect" -> ControlProtocol.disconnect()
                        "join_echo_bot" -> null // Android has no bot-ticket producer role.
                        else -> error("Missing serializer")
                    }
                    if (serialized != null) assertEquals(id, normalize(v), normalize(Json.parseToJsonElement(serialized)))
                }
            }
            return
        }
        val hex = if (kind == "binary") case.getValue("hex").jsonPrimitive.content else buildString {
            append(case.getValue("header_hex").jsonPrimitive.content)
            case.getValue("entries").jsonArray.forEach { entry ->
                val v = entry.jsonObject
                repeat(v.getValue("repeat").jsonPrimitive.int) {
                    append(v.getValue("timestamp_hex").jsonPrimitive.content)
                    append(v.getValue("length_hex").jsonPrimitive.content)
                    append(v.getValue("payload_byte").jsonPrimitive.content.repeat(v.getValue("payload_count").jsonPrimitive.int))
                }
            }
        }
        val bytes = hex.hexBytes()
        val direction = if (case["expected_direction"]?.jsonPrimitive?.int == 2) MediaDirection.Downlink else MediaDirection.Uplink
        val maxFrames = case["max_frames"]?.jsonPrimitive?.long ?: 3000
        if (!case.getValue("accept").jsonPrimitive.boolean) {
            assertThrows(id, IllegalArgumentException::class.java) { AudioFrameCodec.decode(bytes, direction, maxFrames) }
        } else {
            val decoded = AudioFrameCodec.decode(bytes, direction, maxFrames)
            assertArrayEquals(id, bytes, AudioFrameCodec.encode(decoded, maxFrames))
            case["expected"]?.jsonObject?.let { expected ->
                assertEquals(expected.getValue("burst_id").jsonPrimitive.content, decoded.burstId)
                assertEquals(expected.getValue("first_sequence").jsonPrimitive.long, decoded.firstSequence)
                expected.getValue("frames").jsonArray.forEachIndexed { index, entry ->
                    assertEquals(entry.jsonObject.getValue("source_timestamp_ms").jsonPrimitive.long, decoded.sourceTimestampsMs[index])
                    assertArrayEquals(entry.jsonObject.getValue("payload_hex").jsonPrimitive.content.hexBytes(), decoded.opusPackets[index])
                }
            }
        }
    }
    companion object {
        @JvmStatic @Parameterized.Parameters(name = "{0}") fun cases(): List<Array<Any>> =
            listOf("controls.json" to "control", "binary.json" to "binary", "binary_boundaries.json" to "boundary").flatMap { (name, kind) ->
                v5Fixture(name).jsonArray.map { arrayOf(it.jsonObject.getValue("id").jsonPrimitive.content, kind, it.jsonObject) }
            }
    }
}
