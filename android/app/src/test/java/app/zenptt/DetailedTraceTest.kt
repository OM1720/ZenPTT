package app.zenptt

import java.io.ByteArrayOutputStream
import java.io.OutputStream
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.test.*
import kotlinx.serialization.json.*
import org.junit.Assert.*
import org.junit.Test
import org.junit.Rule
import org.junit.rules.TemporaryFolder

@OptIn(ExperimentalCoroutinesApi::class)
class DetailedTraceTest {
    @get:Rule val temporary = TemporaryFolder()
    private class Harness(val scope: TestScope, capacity: Int = TRACE_QUEUE_RECORDS,
                          limit: Long = TRACE_SEGMENT_BYTES, aliases: Int = TRACE_ALIAS_COUNT,
                          open: (() -> OutputStream)? = null) {
        val output = ByteArrayOutputStream()
        var closure = false
        val session = DetailedTraceSession(scope.backgroundScope, { open?.invoke() ?: output },
            { scope.testScheduler.currentTime }, "segment", "process", 151,
            confirmClosed = { closure = true }, queueRecords = capacity,
            segmentBytes = limit, aliasCount = aliases)
        fun rows() = output.toString("UTF-8").lineSequence().filter(String::isNotBlank)
            .map { Json.parseToJsonElement(it).jsonObject }.toList()
        fun finish() { session.close(); scope.runCurrent() }
    }

    @Test fun offDoesNotEvaluateFactsAndCleanClosureFencesLateEvents() = runTest {
        DetailedTrace.session = null
        DetailedTrace.emit(TraceEvent.Produced) { error("must remain lazy") }
        val h = Harness(this); h.session.start()
        h.session.emit(TraceEvent.Produced, TraceFacts(first = 0, count = 1, bytes = 4))
        advanceTimeBy(20)
        h.session.emit(TraceEvent.FinalSequence, TraceFacts(next = 1))
        h.finish(); h.session.emit(TraceEvent.Produced, TraceFacts(count = 99))
        assertTrue(h.closure); assertTrue(h.session.status().closed)
        assertEquals(listOf("header", "event", "event", "end"), h.rows().map { it["kind"]!!.jsonPrimitive.content })
        assertEquals(listOf(1L, 2L, 3L), h.rows().drop(1).map { it["ordinal"]!!.jsonPrimitive.long })
        assertTrue(h.rows().last()["complete"]!!.jsonPrimitive.boolean)
    }

    @Test fun overflowCannotCertifyPositiveEvidenceEvenWhenWriterCloses() = runTest {
        val h = Harness(this, capacity = 1); h.session.start()
        repeat(2) { h.session.emit(TraceEvent.Produced, TraceFacts(first = it.toLong())) }
        h.finish()
        assertEquals(1L, h.session.status().lost); assertFalse(h.closure)
        assertFalse(h.rows().last()["complete"]!!.jsonPrimitive.boolean)
    }

    @Test fun aliasesHideSecretsAndAreBoundedWhileInvalidScalarsLatchFailure() = runTest {
        val h = Harness(this, aliases = 1); h.session.start()
        val secret = "wss://private.test/token?channel=SECRET"
        assertEquals(1L, h.session.alias(secret)); assertEquals(1L, h.session.alias(secret))
        h.session.emit(TraceEvent.Ptt, TraceFacts(alias = 1))
        assertEquals(0L, h.session.alias("other"))
        h.session.emit(TraceEvent.Produced, TraceFacts(bytes = -1))
        h.finish()
        assertFalse(h.output.toString("UTF-8").contains(secret))
        assertEquals(2L, h.session.status().rejected); assertFalse(h.closure)
    }

    @Test fun fileCapacityPreservesIncompleteOriginalWithinBound() = runTest {
        val h = Harness(this, limit = 1100); h.session.start()
        repeat(10) { h.session.emit(TraceEvent.Produced, TraceFacts(first = it.toLong())) }
        h.finish()
        assertTrue(h.output.size() <= 1100); assertEquals("file_full", h.session.status().failure)
        assertFalse(h.closure)
    }

    @Test fun openWriteFlushAndCloseFailuresRemainIsolatedAndNeverConfirmClosure() = runTest {
        for (phase in listOf("open", "write", "flush", "close")) {
            val h = Harness(this, open = {
                if (phase == "open") error("sensitive exception")
                object : OutputStream() {
                    override fun write(b: Int) { if (phase == "write") error("sensitive payload") }
                    override fun flush() { if (phase == "flush") error("secret") }
                    override fun close() { if (phase == "close") error("token") }
                }
            })
            h.session.start(); h.finish()
            assertEquals(phase, "writer_failed", h.session.status().failure)
            assertTrue(h.session.status().closed); assertFalse(h.closure)
        }
    }

    @Test fun eligibilityDoesNotCreateWriterOrDirectory() = runTest {
        val directory = java.io.File("unused-ineligible-trace")
        val controller = DetailedTraceController(directory, backgroundScope, eligible = false,
            nowMs = { testScheduler.currentTime })
        controller.setEnabled(true); runCurrent()
        assertFalse(directory.exists()); assertNull(DetailedTrace.session)
    }

    @Test fun closeTimeoutCannotBecomeCompleteAfterStalledWriterRecovers() = runTest {
        val gate = CompletableDeferred<Unit>()
        val output = ByteArrayOutputStream()
        var confirmed = false
        val session = DetailedTraceSession(backgroundScope, { gate.await(); output },
            { testScheduler.currentTime }, "segment", "process", 151,
            confirmClosed = { confirmed = true })
        session.start(); runCurrent(); session.close()
        advanceTimeBy(TRACE_CLOSE_MS); runCurrent()
        assertEquals("close_timeout", session.status().failure)
        gate.complete(Unit); runCurrent()
        assertTrue(session.status().closed); assertFalse(confirmed)
        assertTrue(output.toString("UTF-8").contains("\"complete\":false"))
    }

    @Test fun observerExceptionAndWriterFailureDoNotEscapeIntoVoice() = runTest {
        val session = DetailedTraceSession(backgroundScope, { error("private startup error") },
            { testScheduler.currentTime }, "segment", "process", 151,
            changed = { error("broken UI observer") })
        session.start(); session.emit(TraceEvent.Service, TraceFacts()); runCurrent()
        assertTrue(session.status().closed)
        assertEquals("writer_failed", session.status().failure)
    }

    @Test fun identicalControlledVoiceInputsPreserveWireLabelsFinalAndCustodyOffOn() = runTest {
        fun scenario(): List<Any> {
            val id = "00112233-4455-6677-8899-aabbccddeeff"
            val outgoing = OutgoingTransmissionState()
            outgoing.configure(AudioPolicy.Default, 1, false)
            outgoing.start(id, 1000)
            assertTrue(outgoing.add(id, byteArrayOf(1, 2), 1000))
            outgoing.finish(id, false, 1020, AudioPolicy.Default.audioLifetimeMs)
            val range = outgoing.nextRange(1020, 1)!!
            val wire = AudioFrameCodec.encode(NetworkAudioEnvelope(MediaDirection.Uplink, id,
                range.firstSequence, range.packets, range.sourceTimestampsMs)).toList()
            outgoing.markRangeSent(range, 1, 1020)
            val final = outgoing.sendableEnds(1020, 1)
            assertEquals(1L, final.single().finalNextSequence)
            val incoming = IncomingAudioStore()
            incoming.initialize("11111111-1111-4111-8111-111111111111", 0)
            assertTrue(incoming.start(id, 0))
            val accepted = incoming.ingest(NetworkAudioEnvelope(MediaDirection.Downlink, id, 0,
                listOf(byteArrayOf(1, 2)), listOf(1000L)), 20000)
            incoming.sealed(id, 1, 1)
            val frame = incoming.poll() as IncomingPoll.Frame
            assertTrue(incoming.commit(frame)); frame.custody.consumed()
            return listOf(wire, range.sourceTimestampsMs, final, accepted, incoming.frameCount())
        }
        DetailedTrace.session = null
        val off = scenario()
        val h = Harness(this); h.session.start(); DetailedTrace.session = h.session
        try { assertEquals(off, scenario()) } finally { DetailedTrace.session = null; h.finish() }
        assertTrue(h.closure)
        assertTrue(h.rows().any { it["event"]?.jsonPrimitive?.content == "Consumed" })
    }

    @Test fun activationIsIdempotentNewSegmentsAreDistinctAndFullStoragePreservesOriginals() = runTest {
        val directory = java.io.File(temporary.root, "trace")
        val states = mutableListOf<TraceStatus>()
        val controller = DetailedTraceController(directory, backgroundScope, eligible = true,
            nowMs = { testScheduler.currentTime }, changed = { states += it })
        val identities = mutableSetOf<String>()
        try {
            repeat(TRACE_RETAINED_SEGMENTS) {
                controller.setEnabled(true)
                val current = DetailedTrace.session!!
                assertTrue(identities.add(current.segment))
                controller.setEnabled(true); assertSame(current, DetailedTrace.session)
                DetailedTrace.emit(TraceEvent.Service) { TraceFacts(reason = TraceReason.Start) }
                controller.setEnabled(false); controller.setEnabled(false); runCurrent()
                assertTrue(current.status().closed)
                assertTrue(java.io.File(directory, "${current.segment}.closed").isFile)
            }
            val originals = directory.listFiles()!!.associate { it.name to it.readBytes().toList() }
            controller.setEnabled(true); runCurrent()
            assertEquals("writer_failed", states.last().failure)
            assertEquals(originals, directory.listFiles()!!.associate { it.name to it.readBytes().toList() })
        } finally { controller.setEnabled(false) }
    }
}
