// Direct client-role projections of immutable normative traces. Device acoustics remain external.
package app.zenptt

import kotlinx.serialization.json.*
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.junit.runners.Parameterized

@RunWith(Parameterized::class)
class ProtocolV5StateTest(private val id: String, private val trace: JsonObject) {
    private val setup = trace.getValue("setup").jsonObject
    private val expect = trace.getValue("expect").jsonObject
    private val steps = trace.getValue("steps").jsonArray.map { it.jsonObject }
    private val burst = "00112233-4455-6677-8899-aabbccddeeff"
    private val incarnation = "10213243-5465-7687-98a9-bacbdcedfe0f"
    private fun JsonObject.number(key: String) = getValue(key).jsonPrimitive.long
    private fun JsonObject.numbers(key: String) = getValue(key).jsonArray.map { it.jsonPrimitive.long }
    private fun packet(first: Long, count: Int, label: Long = 10000) = NetworkAudioEnvelope(
        MediaDirection.Downlink, burst, first, List(count) { byteArrayOf((first + it + 1).toByte()) }, List(count) { label + first + it },
    )
    private fun receiver(capacity: Int = 3000, failures: MutableList<ReceiveFailure> = mutableListOf()) =
        IncomingAudioStore(capacityFrames = capacity, onFailure = failures::add).also { it.initialize(incarnation, 0); check(it.start(burst, 0)) }
    private fun take(store: IncomingAudioStore): IncomingPoll.Frame = (store.poll() as IncomingPoll.Frame).also { check(store.commit(it)) }
    private fun grant(at: Long = 10000, offset: Long = 0) = ControlEvent.PttGranted("1", burst, 0, at, at + 3000, at + 60000, offset, 1)

    @Test fun clientProjectionMatchesIndependentTrace() {
        when (id) {
            "clock_even", "clock_odd", "clock_reject_order", "clock_reject_negative_rtt", "clock_reject_duration" -> {
                val values = (setup["sample"] ?: steps.first().getValue("sample")).jsonArray.map { it.jsonPrimitive.long }
                val sample = ClockSample(0, values[0], values[1], values[2], values[3])
                if (id.startsWith("clock_reject")) {
                    assertThrows(IllegalArgumentException::class.java) { sample.mapping(AudioPolicy.Default) }
                } else {
                    val (offset, error) = sample.mapping(AudioPolicy.Default)
                    assertEquals(expect.number("offset_ms"), offset); assertEquals(expect.number("error_ms"), error)
                    if (id == "clock_even") {
                        val sender = OutgoingAudioStore(); sender.start(burst, 1000, grant(810, offset))
                        sender.add(burst, byteArrayOf(0xaa.toByte()), steps.first().number("at_ms"))
                        val first = sender.nextRange(1040, 1)!!; sender.markRangeSent(first, 1, 1040)
                        val retry = sender.nextRange(1060, 2)!!
                        assertEquals(expect.numbers("labels"), first.sourceTimestampsMs + retry.sourceTimestampsMs)
                    }
                }
            }
            "enqueue_irregular" -> {
                val sender = OutgoingTransmissionState(); sender.start(burst, setup.number("grant_ms"), grant())
                steps.filter { it["op"]?.jsonPrimitive?.content == "enqueue" }.forEach {
                    sender.add(burst, it.getValue("packet_hex").jsonPrimitive.content.hexBytes(), it.number("at_ms"))
                }
                val first = sender.nextRange(expect.number("fresh_send_at"), 1)!!
                assertEquals(expect.numbers("labels"), first.sourceTimestampsMs)
                assertEquals(expect.number("fresh_send_at"), first.oldestCapturedAtMs + AudioPolicy.Default.groupWaitMs)
                sender.markRangeSent(first, 1, expect.number("fresh_send_at")); sender.beginReplay()
                val retry = sender.nextRange(10100, 2)!!
                assertEquals(expect.numbers("retry_labels"), retry.sourceTimestampsMs); assertFalse(sender.needsFreshFrames(retry))
            }
            "group_full_stop", "group_n1_helper", "byte_limit_group" -> {
                val policy = if (id == "group_n1_helper") AudioPolicy.Default.copy(groupFrames = 1)
                    else if (id == "byte_limit_group") AudioPolicy.Default.copy(groupFrames = 50) else AudioPolicy.Default
                val sender = OutgoingTransmissionState(); sender.configure(policy, 1, false); sender.start(burst, 0)
                val count = if (id == "group_n1_helper") 1 else 4
                repeat(count) { sender.add(burst, ByteArray(if (id == "byte_limit_group") 1275 else 1) { 1 }, it * 20L) }
                val first = sender.nextRange(60, 1)!!
                assertFalse(sender.needsFreshFrames(first))
                if (id == "byte_limit_group") {
                    assertEquals(expect.number("first_batch_frames").toInt(), first.packets.size)
                    assertEquals(expect.number("first_batch_bytes").toInt(), AudioFrameCodec.encode(NetworkAudioEnvelope(MediaDirection.Uplink, burst, 0, first.packets, first.sourceTimestampsMs)).size)
                } else {
                    val batches = mutableListOf(first.packets.size.toLong()); sender.markRangeSent(first, 1, 60)
                    sender.finish(burst, false, 60, 5000)
                    sender.nextRange(60, 1)?.let { batches += it.packets.size.toLong() }
                    assertEquals(expect.numbers("batch_counts"), batches)
                }
            }
            "ack_is_not_receipt", "interrupted_not_success", "late_terminal", "unconfirmed_closed" -> {
                val sender = OutgoingTransmissionState(); sender.start(burst, 12000)
                repeat(setup.number("produced").toInt()) { sender.add(burst, byteArrayOf(1), 12000) }
                val token = sender.finish(burst, id == "interrupted_not_success", 12000, 5000)!!
                sender.acknowledge(burst, 3, 1, 12000, null)
                assertEquals(0, sender.frameCount()); assertTrue(sender.hasPendingCompletion())
                if (id == "ack_is_not_receipt") assertNull(sender.sealCompleted(burst, token))
                else if (id == "unconfirmed_closed") {
                    assertFalse(sender.completionExpired(setup.number("local_wait_deadline_ms")))
                    assertTrue(sender.completionExpired(setup.number("local_wait_deadline_ms") + 1))
                    assertNull(sender.sealCompleted(burst, token))
                } else {
                    sender.ended(testEnded(burst, 0, "sealed", "complete", 3))
                    val result = sender.sealCompleted(burst, token)!!
                    assertEquals(expect.getValue("success").jsonPrimitive.boolean, !result.interrupted)
                    assertEquals(3L, result.expectedFinal)
                }
            }
            "range_refusal_sender" -> {
                val sender = OutgoingAudioStore(); sender.start(burst, 10000)
                repeat(setup.number("produced").toInt()) { sender.add(burst, byteArrayOf(1), 10000) }
                val step = steps.single(); sender.reject(burst, step.number("first"), step.number("next"), step.getValue("reason").jsonPrimitive.content)
                val recovered = mutableListOf<Long>()
                while (true) {
                    val range = sender.nextRange(10000, 2) ?: break
                    recovered += range.packets.indices.map { range.firstSequence + it }; sender.markRangeSent(range, 2, 10000)
                }
                assertEquals(expect.numbers("recovery"), recovered); assertTrue(sender.pendingSkips(10000).isEmpty())
                assertEquals(expect.number("produced"), sender.finish(burst))
            }
            "lifetime" -> {
                val sender = OutgoingAudioStore(); sender.start(burst, setup.number("grant_ms")); sender.add(burst, byteArrayOf(1), setup.number("label"))
                expect.numbers("live_at").forEach { assertNotNull(sender.nextRange(it, 1)) }
                expect.numbers("expired_at").forEach { assertNull(sender.nextRange(it, 1)) }
                val receiver = receiver(); receiver.ingest(packet(0, 1), 999999); receiver.closeProtocol()
                assertEquals(expect.numbers("receiver_held"), listOf((receiver.poll() as IncomingPoll.Frame).sequence))
                assertEquals(1, receiver.frameCount())
            }
            "M_before_B", "B_before_M" -> {
                val at = setup.number("grant_ms"); val g = grant(at).copy(leaseExpiresAtMs = at + 60000)
                val sender = OutgoingBurst(burst, at, grant = g)
                repeat(setup.number("produced").toInt()) { sender.add(byteArrayOf(1), at) }
                if (id == "M_before_B") assertFalse(sender.producerAllowed(setup.number("checkpoint_ms")))
                else { assertTrue(sender.producerAllowed(expect.number("T"))); assertFalse(sender.producerAllowed(expect.number("T") + 1)) }
                assertEquals(expect.number("produced"), sender.nextSequence)
            }
            "custody_prefix", "capacity_pause" -> {
                val failures = mutableListOf<ReceiveFailure>(); val s = receiver(setup.number("capacity_frames").toInt(), failures)
                assertTrue(s.ingest(packet(0, 4)) is IncomingIngestResult.Overflow)
                assertEquals(ListenCursor(0, 3), s.listenCursor()); assertFalse(s.hasCapacity())
                val first = take(s); assertEquals(3, s.frameCount()); first.custody.consumed()
                assertTrue(s.hasCapacity()); assertEquals(2, s.frameCount())
                if (id == "custody_prefix") {
                    s.initialize(incarnation, 0); s.reset(ListenCursor(1, 0)); s.initialize(steps.last().getValue("incarnation").jsonPrimitive.content, 0)
                    val rest = listOf(take(s), take(s))
                    assertEquals(expect.numbers("held_after"), rest.map { it.sequence })
                    assertTrue(rest.all { it.incarnationId == expect.getValue("old_incarnation").jsonPrimitive.content })
                }
                assertEquals("intake_refused", failures.single().phase)
            }
            "malformed_no_prefix", "duplicate_conflict", "replay_gap_once" -> {
                val s = receiver()
                if (id == "malformed_no_prefix") {
                    assertEquals(IncomingIngestResult.Rejected, s.ingest(packet(0, 2).copy(sourceTimestampsMs = listOf(10001, 10000))))
                    assertEquals(expect.number("resolved"), s.listenCursor().nextSequence); assertEquals(0, s.frameCount())
                } else {
                    val original = NetworkAudioEnvelope(MediaDirection.Downlink, burst, 0, listOf("aa".hexBytes()), listOf(10000))
                    s.ingest(original)
                    if (id == "duplicate_conflict") {
                        assertEquals(IncomingIngestResult.Rejected, s.ingest(original.copy(opusPackets = listOf("bb".hexBytes()))))
                        assertEquals(expect.number("P"), s.listenCursor().nextSequence)
                    } else {
                        s.ingest(original); s.gaps(burst, listOf(AudioSequenceRange(0, 1)))
                    }
                    s.closeProtocol(); val first = take(s); first.custody.consumed()
                    assertArrayEquals("aa".hexBytes(), first.packet)
                    assertTrue(s.poll() is IncomingPoll.BurstEnded); assertEquals(0, s.frameCount())
                }
            }
            "backlog", "decoder_tail", "outcome_dimensions", "role_validation", "clock_discontinuity", "local_failure" -> {
                val losses = mutableListOf<ReceiveFailure>(); val s = receiver(10, losses)
                val count = when (id) { "outcome_dimensions", "local_failure" -> 2; "role_validation", "clock_discontinuity" -> 1; else -> 3 }
                s.ingest(packet(0, count), 16000); s.closeProtocol()
                if (id == "backlog") { // A continuing burst admits new data while an earlier prefix remains held.
                    val live = receiver(10); live.ingest(packet(0, 4)); live.closeProtocol()
                    val first = take(live); first.custody.consumed()
                    assertEquals(expect.numbers("held"), List(3) { take(live).sequence }); assertTrue(live.hasCapacity())
                } else if (id == "decoder_tail") {
                    val ledger = PlaybackConsumptionLedger(); val consumed = mutableListOf<Long>()
                    repeat(count) { val frame = take(s); ledger.submitted((it + 1) * 960L, { frame.custody.consumed(); consumed += frame.sequence }, frame.custody::lost) }
                    assertEquals(3, s.frameCount()); assertTrue(consumed.isEmpty()); ledger.advance(2880)
                    assertEquals(expect.numbers("consumed"), consumed); assertEquals(0, s.frameCount())
                } else if (id == "role_validation") {
                    assertEquals(1, s.frameCount()); take(s).custody.lost("decode_failure")
                    assertEquals(expect.getValue("local_loss_phase").jsonPrimitive.content, losses.single().phase)
                } else if (id == "outcome_dimensions") {
                    assertEquals(expect.number("receiver_custody").toInt(), s.frameCount())
                    take(s).custody.consumed(); assertEquals(1, s.frameCount())
                } else if (id == "clock_discontinuity") {
                    val b = OutgoingBurst(burst, 10000, grant = grant()); b.add(byteArrayOf(1), 10000)
                    assertFalse(b.producerAllowed(9999)); assertEquals(expect.numbers("queued_labels"), b.rangeForGeneration(1).map { it.sourceTimestampMs })
                    assertEquals(expect.numbers("held_downlink"), listOf((s.poll() as IncomingPoll.Frame).sequence))
                } else {
                    s.clear(); assertEquals(expect.numbers("held"), List(count) { take(s).sequence })
                }
            }
            "incarnation" -> {
                val s = receiver(); s.ingest(packet(0, 2)); val next = steps.first().getValue("incarnation").jsonPrimitive.content
                s.initialize(next, 0); s.start(burst, 0); s.ingest(packet(0, 1)); s.closeProtocol()
                val first = take(s); take(s); check(s.commit(s.poll())); val fresh = take(s)
                assertEquals(expect.getValue("play_order").jsonArray.map { it.jsonPrimitive.content }, listOf(first.incarnationId, fresh.incarnationId))
            }
            else -> error("Missing client projection for $id")
        }
    }
    companion object {
        @JvmStatic @Parameterized.Parameters(name = "{0}") fun cases(): List<Array<Any>> {
            val ids = setOf("clock_even", "clock_odd", "clock_reject_order", "clock_reject_negative_rtt", "clock_reject_duration",
                "enqueue_irregular", "group_full_stop", "group_n1_helper", "byte_limit_group", "ack_is_not_receipt", "interrupted_not_success",
                "late_terminal", "unconfirmed_closed", "range_refusal_sender", "lifetime", "M_before_B", "B_before_M", "custody_prefix",
                "capacity_pause", "malformed_no_prefix", "duplicate_conflict", "replay_gap_once", "backlog", "decoder_tail", "outcome_dimensions",
                "role_validation", "clock_discontinuity", "local_failure", "incarnation")
            return v5Fixture("traces.json").jsonArray.map { it.jsonObject }.filter { it.getValue("id").jsonPrimitive.content in ids }
                .map { arrayOf(it.getValue("id").jsonPrimitive.content, it) }.also { check(it.size == ids.size) }
        }
    }
}
