// Records opt-in debug events to bounded local JSONL segments using typed facts and identity aliases.

package app.zenptt

import android.os.SystemClock
import java.io.File
import java.io.OutputStream
import java.util.UUID
import java.util.concurrent.atomic.AtomicLong
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.launch
import kotlinx.serialization.json.*

internal const val TRACE_QUEUE_RECORDS = 8192
internal const val TRACE_RECORD_BYTES = 768
internal const val TRACE_SEGMENT_BYTES = 64L * 1024 * 1024
internal const val TRACE_RETAINED_SEGMENTS = 4
internal const val TRACE_ALIAS_COUNT = 4096
internal const val TRACE_CLOSE_MS = 5000L

// No event accepts arbitrary strings, payloads or exception text.
internal enum class TraceEvent {
    Service, Support, Transport, Validation, Heartbeat, Clock, Ptt, Capture,
    EncoderReady, CaptureStopped, Produced, FinalSequence, Group, PublicSend,
    Skip, Ack, Recovery, Result, Listen, Reset, Custody, Decode, Playback,
    Consumed, Loss, Route, Permission, Power,
}

internal enum class TraceReason {
    None, Start, Stop, Accepted, Refused, Stale, Invalid, Expired, Capacity,
    Requested, Granted, Denied, Released, Enqueued, Written, Drained, Failed,
}

internal enum class TraceControl {
    Join, Resume, Disconnect, Ping, PttRequest, PttCancel, UplinkSkip, BurstEnd, Listen,
    Snapshot, ResumeRejected, ChannelState, PttGranted, PttDenied, UplinkAck,
    AudioRejected, BurstStarted, BurstReleased, BurstGaps, BurstSealed, ListenReset, PttEnded, Pong, Error,
}

internal fun ControlEvent.traceControl(): TraceControl = when (this) {
    is ControlEvent.Snapshot -> TraceControl.Snapshot
    is ControlEvent.ResumeRejected -> TraceControl.ResumeRejected
    is ControlEvent.ChannelState -> TraceControl.ChannelState
    is ControlEvent.PttGranted -> TraceControl.PttGranted
    is ControlEvent.PttDenied -> TraceControl.PttDenied
    is ControlEvent.UplinkAck -> TraceControl.UplinkAck
    is ControlEvent.AudioRejected -> TraceControl.AudioRejected
    is ControlEvent.BurstStarted -> TraceControl.BurstStarted
    is ControlEvent.BurstReleased -> TraceControl.BurstReleased
    is ControlEvent.BurstGaps -> TraceControl.BurstGaps
    is ControlEvent.BurstSealed -> TraceControl.BurstSealed
    is ControlEvent.ListenReset -> TraceControl.ListenReset
    is ControlEvent.PttEnded -> TraceControl.PttEnded
    is ControlEvent.Pong -> TraceControl.Pong
    is ControlEvent.Error -> TraceControl.Error
}

internal data class TraceFacts(
    val generation: Long? = null, val operation: Long? = null, val alias: Long? = null,
    val first: Long? = null, val next: Long? = null, val count: Long? = null,
    val bytes: Long? = null, val time: Long? = null, val deadline: Long? = null,
    val offset: Long? = null, val returned: Long? = null, val accepted: Boolean? = null,
    val reason: TraceReason = TraceReason.None,
    val control: TraceControl? = null, val inbound: Boolean? = null,
) {
    fun json(): JsonObject = buildJsonObject {
        put("reason", reason.name)
        listOf("generation" to generation, "operation" to operation, "alias" to alias,
            "first" to first, "next" to next, "count" to count, "bytes" to bytes,
            "time" to time, "deadline" to deadline, "offset" to offset, "returned" to returned).forEach { (key, value) ->
            if (value != null) put(key, value)
        }
        accepted?.let { put("accepted", it) }
        control?.let { put("control", it.name) }
        inbound?.let { put("inbound", it) }
    }

    fun valid(): Boolean = listOf(generation, operation, alias, first, next, count,
        bytes, time, deadline, returned).all { it == null || it in 0..AudioFrameCodec.MAX_SAFE_INTEGER } &&
        (offset == null || offset in -AudioFrameCodec.MAX_SAFE_INTEGER..AudioFrameCodec.MAX_SAFE_INTEGER)
}

internal data class TraceStatus(
    val enabled: Boolean = false, val closing: Boolean = false,
    val segment: String? = null, val failure: String? = null,
    val lost: Long = 0, val rejected: Long = 0, val closed: Boolean = false,
) {
    val label: String get() = when {
        failure != null -> "Incomplete: $failure"
        closing -> "Closing local trace"
        enabled -> "Recording locally"
        closed -> if (lost == 0L && rejected == 0L) "Closed local trace" else "Incomplete local trace"
        else -> "Off"
    }
}

// One service owns activation. Callbacks see a volatile reference and do no work while off.
internal object DetailedTrace {
    @Volatile internal var session: DetailedTraceSession? = null

    fun emit(event: TraceEvent, facts: DetailedTraceSession.() -> TraceFacts = { TraceFacts() }) {
        val current = session ?: return
        runCatching { current.emit(event, current.facts()) }.onFailure { current.reject() }
    }

}

internal class DetailedTraceSession(
    private val scope: CoroutineScope,
    private val open: suspend () -> OutputStream,
    private val nowMs: () -> Long,
    val segment: String,
    val process: String,
    val version: Int,
    private val changed: (TraceStatus) -> Unit = {},
    private val confirmClosed: () -> Unit = {},
    queueRecords: Int = TRACE_QUEUE_RECORDS,
    private val segmentBytes: Long = TRACE_SEGMENT_BYTES,
    private val aliasCount: Int = TRACE_ALIAS_COUNT,
) {
    private data class Record(val ordinal: Long, val elapsed: Long, val event: TraceEvent, val facts: TraceFacts)
    private val queue = Channel<Record>(queueRecords)
    private val lost = AtomicLong()
    private val rejected = AtomicLong()
    private val lock = Any()
    private val aliases = HashMap<String, Long>()
    val origin = nowMs()
    private var ordinal = 0L
    private var lastElapsed = 0L
    @Volatile private var admission = true
    @Volatile private var failure: String? = null
    @Volatile private var closed = false
    private var writer: Job? = null

    fun status(): TraceStatus = TraceStatus(admission, !admission && !closed, segment,
        failure, lost.get(), rejected.get(), closed)

    private fun notifyStatus() { runCatching { changed(status()) } }

    private fun fail(code: String) {
        val first = synchronized(lock) {
            if (failure != null) false else { failure = code; true }
        }
        if (first) notifyStatus()
    }

    fun reject() { rejected.incrementAndGet(); fail("rejected") }

    fun alias(identity: String): Long = synchronized(lock) {
        if (!admission) return@synchronized 0L
        if (identity.length > 128) { reject(); return@synchronized 0L }
        aliases[identity] ?: if (aliases.size < aliasCount) {
            (aliases.size + 1L).also { aliases[identity] = it }
        } else { reject(); 0L }
    }

    fun emit(event: TraceEvent, facts: TraceFacts) = synchronized(lock) {
        if (!admission) return@synchronized
        if (!facts.valid()) { reject(); return@synchronized }
        val elapsed = nowMs() - origin
        if (elapsed < lastElapsed) { reject(); return@synchronized }
        lastElapsed = elapsed
        val record = Record(++ordinal, elapsed, event, facts)
        if (!queue.trySend(record).isSuccess) { lost.incrementAndGet(); fail("queue_full") }
    }

    fun start() {
        check(writer == null)
        notifyStatus()
        writer = scope.launch {
            var bytes = 0L
            try {
                open().use { output ->
                    fun write(value: JsonObject, terminal: Boolean = false): Boolean {
                        val encoded = (value.toString() + "\n").toByteArray(Charsets.UTF_8)
                        if (encoded.size > TRACE_RECORD_BYTES) { reject(); return false }
                        val limit = segmentBytes - if (terminal) 0 else TRACE_RECORD_BYTES
                        if (bytes + encoded.size > limit) { fail("file_full"); return false }
                        output.write(encoded); bytes += encoded.size
                        return true
                    }
                    write(buildJsonObject {
                        put("kind", "header"); put("schema", 1); put("segment", segment)
                        put("process", process); put("version", version); put("origin", origin)
                    })
                    for (record in queue) {
                        write(buildJsonObject {
                            put("kind", "event"); put("ordinal", record.ordinal)
                            put("elapsed", record.elapsed); put("event", record.event.name)
                            put("facts", record.facts.json())
                        })
                    }
                    write(buildJsonObject {
                        put("kind", "end"); put("ordinal", ordinal + 1)
                        put("lost", lost.get()); put("rejected", rejected.get())
                        put("complete", failure == null && lost.get() == 0L && rejected.get() == 0L)
                    }, terminal = true)
                    output.flush()
                }
                synchronized(lock) {
                    if (failure == null && lost.get() == 0L && rejected.get() == 0L) confirmClosed()
                    closed = true
                }
            } catch (_: Exception) {
                fail("writer_failed")
            } finally {
                synchronized(lock) { admission = false; aliases.clear(); queue.cancel(); closed = true }
                notifyStatus()
            }
        }
    }

    fun close() = synchronized(lock) {
        if (!admission) return@synchronized
        admission = false
        queue.close()
        notifyStatus()
        scope.launch {
            delay(TRACE_CLOSE_MS)
            synchronized(lock) { if (!closed) fail("close_timeout") }
        }
    }
}

internal class DetailedTraceController(
    private val directory: File,
    private val scope: CoroutineScope,
    private val eligible: Boolean = BuildConfig.DEBUG,
    private val nowMs: () -> Long = SystemClock::elapsedRealtime,
    private val changed: (TraceStatus) -> Unit = {},
) {
    @Volatile private var current: DetailedTraceSession? = null

    fun status(): TraceStatus = current?.status() ?: TraceStatus()

    @Synchronized fun setEnabled(enabled: Boolean) {
        if (!enabled) {
            synchronized(DetailedTrace) {
                if (DetailedTrace.session === current) DetailedTrace.session = null
            }
            current?.close()
            return
        }
        if (!eligible || current?.status()?.let { it.enabled || !it.closed } == true) return
        val identity = UUID.randomUUID().toString()
        val session = DetailedTraceSession(scope, open = {
            check(directory.isDirectory || directory.mkdirs())
            check(directory.listFiles { file -> file.extension == "jsonl" }?.size?.let { it < TRACE_RETAINED_SEGMENTS } == true)
            File(directory, "$identity.jsonl").apply { check(createNewFile()) }.outputStream().buffered()
        }, nowMs, identity, PROCESS_ID, BuildConfig.VERSION_CODE, changed,
            confirmClosed = { check(File(directory, "$identity.closed").createNewFile()) })
        synchronized(DetailedTrace) {
            if (DetailedTrace.session?.status()?.let { !it.closed } == true) {
                runCatching { changed(TraceStatus(failure = "trace_busy")) }
                return
            }
            current = session
            DetailedTrace.session = session
        }
        session.start()
    }

    private companion object { val PROCESS_ID = UUID.randomUUID().toString() }
}
