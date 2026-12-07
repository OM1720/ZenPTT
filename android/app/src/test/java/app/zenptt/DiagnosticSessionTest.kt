package app.zenptt

import java.io.File
import java.util.UUID
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlinx.serialization.json.*
import org.junit.Assert.*
import org.junit.Test
import org.junit.Rule
import org.junit.rules.TemporaryFolder

class DiagnosticSessionTest {
    @get:Rule val temporary = TemporaryFolder()

    @Test fun journalReplaysOnlyWithinTheOriginalCollection() {
        val journal = File(temporary.root, "queue.json")
        val period = UUID.randomUUID().toString()
        val restored = CountDownLatch(1)
        val activated = CountDownLatch(1)
        val address = "wss://example.test"
        val first = DiagnosticSession(address, nowMs = { 0 }, version = "fixture",
            journalFile = journal, changed = { enabled, _ -> if (enabled) activated.countDown() })
        first.setEnabled(true, period = period, confirmed = true)
        assertTrue(activated.await(5, TimeUnit.SECONDS))
        first.record("ux", mapOf("action" to "ptt", "state" to "new_attempt", "attempt" to first.nextAttempt()))
        val originalId = Json.parseToJsonElement(first.snapshot()).jsonObject["sessionId"]
        first.pause()
        val restarted = DiagnosticSession(address, nowMs = { 0 }, version = "fixture",
            journalFile = journal, changed = { enabled, _ -> if (enabled) restored.countDown() })
        restarted.setEnabled(true, period = period, confirmed = true)
        assertTrue(restored.await(5, TimeUnit.SECONDS))
        assertEquals(originalId, Json.parseToJsonElement(restarted.snapshot()).jsonObject["sessionId"])
        assertTrue(restarted.snapshot().contains("new_attempt"))
        assertEquals(2, restarted.nextAttempt())
        restarted.setEnabled(false, confirmed = true)
        val nextEnabled = CountDownLatch(1)
        val next = DiagnosticSession(address, nowMs = { 0 }, version = "fixture",
            journalFile = journal, changed = { enabled, _ -> if (enabled) nextEnabled.countDown() })
        next.setEnabled(true, period = UUID.randomUUID().toString(), confirmed = true)
        assertTrue(nextEnabled.await(5, TimeUnit.SECONDS))
        assertFalse(next.snapshot().contains("new_attempt"))
        next.setEnabled(false, confirmed = true)
    }
    private class Harness {
        var now = 0L
        val bodies = mutableListOf<ByteArray>()
        val callbacks = mutableListOf<(DiagnosticUploadResult) -> Unit>()
        var canceled = 0
        val session = DiagnosticSession("wss://example.test", version = "1.2.3",
            nowMs = { now }, wallMs = { 1700000000000 }, jitter = { 0 },
            uploader = DiagnosticBatchUploader { _, bytes, callback ->
                bodies += bytes.copyOf(); callbacks += callback
                { canceled++ }
            })
        fun snapshot() = Json.parseToJsonElement(session.snapshot()).jsonObject
        fun advance(value: Long) { now += value; session.pump() }
        fun reply(index: Int, status: Int, retryMs: Long = 0) {
            val id = Json.parseToJsonElement(bodies[index].toString(Charsets.UTF_8)).jsonObject["batchId"]!!.jsonPrimitive.content
            callbacks[index](DiagnosticUploadResult(status, id, retryMs))
        }
    }

    @Test fun captureRouteFailuresReachTheUploadWithDistinctEvidence() {
        val h = Harness()
        h.session.setEnabled(true)
        val mic = android.media.AudioDeviceInfo.TYPE_BUILTIN_MIC
        val usb = android.media.AudioDeviceInfo.TYPE_USB_HEADSET
        val bluetooth = android.media.AudioDeviceInfo.TYPE_BLUETOOTH_SCO
        recordCaptureRouteFailure("requesting", null, null, h.session::record)
        recordCaptureRouteFailure("preparing", null, null, h.session::record)
        recordCaptureRouteFailure("ready", mic, null, h.session::record)
        recordCaptureRouteFailure("ready", mic, mic, h.session::record)
        recordCaptureRouteFailure("transmitting", bluetooth, usb, h.session::record)
        recordCaptureRouteFailure("disconnect", null, null, h.session::record)
        h.advance(3000)

        val events = Json.parseToJsonElement(h.bodies.single().decodeToString()).jsonObject["events"]!!.jsonArray.drop(1)
        val expected = events.filter { it.jsonObject["event"]!!.jsonPrimitive.content == "device_changed" }
        assertEquals(listOf("phone", "phone", "bluetooth"), expected.map {
            it.jsonObject["values"]!!.jsonObject["route"]!!.jsonPrimitive.content
        })
        val errors = events.filter { it.jsonObject["event"]!!.jsonPrimitive.content == "error" }
            .map { it.jsonObject["values"]!!.jsonObject }
        assertEquals(listOf("requesting", "preparing", "ready", "ready", "transmitting", "disconnect"),
            errors.map { it["state"]!!.jsonPrimitive.content })
        assertEquals(listOf(null, null, false, true, true, null), errors.map { it["available"]?.jsonPrimitive?.boolean })
        assertEquals(listOf(null, null, "unknown", "phone", "headset", null), errors.map { it["route"]?.jsonPrimitive?.content })
    }

    @Test fun offPrivacyAndClear() {
        val h = Harness()
        h.session.record("user_action", mapOf("action" to "connect"))
        assertEquals(0, h.session.sizeBytes())
        h.session.setEnabled(true)
        h.session.record("error", mapOf("message" to "SECRET"))
        h.session.record("error", mapOf("reason" to "SECRET"))
        assertFalse(h.session.snapshot().contains("SECRET"))
        assertEquals(h.snapshot(), h.snapshot())
        h.session.setEnabled(false)
        assertEquals(0, h.session.sizeBytes())
        assertFalse(h.snapshot()["pending"]!!.jsonPrimitive.boolean)
    }

    @Test fun sharedFixtureAndPinnedBudget() {
        val h = Harness()
        val fixtureFile = generateSequence(File(requireNotNull(System.getProperty("user.dir")))) { it.parentFile }
            .map { File(it, "web/fixtures/diagnostics-v2.json") }.first { it.isFile }
        val fixture = Json.parseToJsonElement(fixtureFile.readText()).jsonObject
        h.session.setEnabled(true)
        fixture["events"]!!.jsonArray.drop(1).forEach { raw ->
            val event = raw.jsonObject
            h.now = event["offsetMs"]!!.jsonPrimitive.long
            val values: Map<String, Any> = event["values"]!!.jsonObject.mapValues { (_, value) ->
                val scalar = value.jsonPrimitive
                if (scalar.isString) scalar.content else scalar.long
            }
            h.session.record(event["event"]!!.jsonPrimitive.content, values)
        }
        h.advance(3000)
        assertEquals(fixture["events"], h.snapshot()["inFlight"]!!.jsonObject["events"])
        assertTrue(h.bodies.single().size <= DIAGNOSTIC_BATCH_BYTES)
        repeat(10000) { count ->
            h.session.record("state_changed", mapOf("count" to count))
            assertTrue(h.session.sizeBytes() <= DIAGNOSTIC_BUFFER_BYTES)
        }
        assertTrue(h.snapshot()["droppedEvents"]!!.jsonPrimitive.long > 0)
        assertArrayEquals(h.bodies.single(), h.snapshot()["inFlight"]!!.toString().toByteArray())
    }

    @Test fun voiceIdleCancellationAndRetryIdentity() {
        val h = Harness()
        h.session.setEnabled(true)
        h.advance(2999)
        assertTrue(h.bodies.isEmpty())
        h.advance(1)
        h.session.voiceBusy(true)
        assertEquals(1, h.canceled)
        h.reply(0, 201)
        h.advance(10000)
        assertEquals(1, h.bodies.size)
        h.session.voiceBusy(false)
        h.advance(2999)
        assertEquals(1, h.bodies.size)
        h.advance(1)
        assertArrayEquals(h.bodies[0], h.bodies[1])
        h.reply(1, 429, 5000)
        h.advance(4999)
        assertEquals(2, h.bodies.size)
        h.advance(1)
        h.reply(2, 201)
        assertFalse(h.snapshot()["pending"]!!.jsonPrimitive.boolean)
    }

    @Test fun recoverySurvivesOrdinaryOverflowAndPinned429() {
        val h = Harness()
        h.session.setEnabled(true)
        h.advance(3000)
        h.reply(0, 429, 5000)
        val file = generateSequence(File(requireNotNull(System.getProperty("user.dir")))) { it.parentFile }
            .map { File(it, "web/fixtures/diagnostics-v2-recovery.json") }.first { it.isFile }
        val chain = Json.parseToJsonElement(file.readText()).jsonArray.drop(1).map { it.jsonObject }
        repeat(4000) { h.session.record("state_changed", mapOf("count" to it)) }
        chain.forEach { event ->
            val values = event.getValue("values").jsonObject.mapValues { (_, value) ->
                val scalar = value.jsonPrimitive
                if (scalar.isString) scalar.content else scalar.long
            }
            h.session.record(event.getValue("event").jsonPrimitive.content, values)
        }
        h.now--
        repeat(4000) { h.session.record("state_changed", mapOf("count" to it)) }
        assertTrue(h.session.sizeBytes() <= DIAGNOSTIC_BUFFER_BYTES)
        assertTrue(h.snapshot().getValue("droppedEvents").jsonPrimitive.long > 0)
        h.advance(5000)
        assertEquals(1, h.bodies.size)
        h.advance(1)
        assertArrayEquals(h.bodies[0], h.bodies[1])
        h.reply(1, 201)
        h.session.pump()
        assertTrue(h.bodies[2].size <= DIAGNOSTIC_BATCH_BYTES)
        val events = Json.parseToJsonElement(h.bodies[2].decodeToString()).jsonObject.getValue("events")
            .jsonArray.map { it.jsonObject }
        assertEquals(chain.map { it.getValue("values") },
            events.filter { it.getValue("event").jsonPrimitive.content != "state_changed" }.map { it.getValue("values") })
        for (key in listOf("seq", "offsetMs")) {
            val numbers = events.map { it.getValue(key).jsonPrimitive.long }
            assertEquals(numbers.sorted(), numbers)
        }
    }

    @Test fun priorityOnlyOverflowKeepsNewestIncidents() {
        val h = Harness()
        h.session.setEnabled(true)
        repeat(4000) {
            h.session.record("transport", mapOf("action" to "retry", "reason" to "pong_timeout",
                "generation" to 1, "operation" to it))
        }
        val snapshot = h.snapshot()
        val events = snapshot.getValue("events").jsonArray
        val dropped = snapshot.getValue("droppedEvents").jsonPrimitive.long
        assertTrue(dropped in 1..4000)
        assertEquals(dropped, events.first().jsonObject.getValue("seq").jsonPrimitive.long)
        assertEquals(3999, events.last().jsonObject.getValue("values").jsonObject.getValue("operation").jsonPrimitive.int)
        assertTrue(h.session.sizeBytes() <= DIAGNOSTIC_BUFFER_BYTES)
    }

    @Test fun disableFencesCompletionAndPermanentErrorsSuspend() {
        val h = Harness()
        h.session.setEnabled(true)
        h.advance(3000)
        val previous = h.snapshot()["sessionId"]
        h.session.setEnabled(false); h.session.setEnabled(true)
        h.reply(0, 201)
        assertNotEquals(previous, h.snapshot()["sessionId"])
        assertTrue(h.snapshot()["pending"]!!.jsonPrimitive.boolean)
        h.advance(3000)
        h.reply(1, 422)
        h.advance(120000)
        assertEquals(2, h.bodies.size)
        h.session.changeAddress("wss://different.test")
        assertFalse(h.snapshot()["enabled"]!!.jsonPrimitive.boolean)
        assertEquals(0, h.session.sizeBytes())
    }

    @Test fun canceledHttpStillReservesPayloadBudgetAfterOffOn() {
        val h = Harness()
        h.session.setEnabled(true)
        repeat(200) { h.session.record("state_changed", mapOf("count" to it)) }
        h.advance(3000)
        val oldWireBytes = h.bodies.single().size
        h.session.setEnabled(false); h.session.setEnabled(true)
        repeat(10000) { h.session.record("state_changed", mapOf("count" to it)) }
        val queued = h.snapshot()["events"]!!.jsonArray.sumOf { it.toString().toByteArray(Charsets.UTF_8).size }
        assertTrue(queued + oldWireBytes <= DIAGNOSTIC_BUFFER_BYTES)
        assertEquals(queued + oldWireBytes, h.session.sizeBytes())
        assertEquals(JsonNull, h.snapshot()["inFlight"])
        h.reply(0, 201)
        assertEquals(queued, h.session.sizeBytes())
        assertTrue(h.snapshot()["pending"]!!.jsonPrimitive.boolean)
    }
}
