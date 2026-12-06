// Opt-in RAM diagnostics. No voice lock, socket, or audio data belongs to this uploader.
package app.zenptt

import android.os.SystemClock
import java.io.IOException
import java.util.ArrayDeque
import java.util.UUID
import java.util.concurrent.TimeUnit
import kotlinx.serialization.json.*
import okhttp3.Call
import okhttp3.Callback
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response

internal const val DIAGNOSTIC_BUFFER_BYTES = 256 * 1024
internal const val DIAGNOSTIC_BATCH_BYTES = 16 * 1024
internal const val DIAGNOSTIC_IDLE_MS = 3_000L

internal data class DiagnosticUploadResult(val status: Int, val receipt: String? = null, val retryMs: Long = 0)

internal fun interface DiagnosticBatchUploader {
    fun upload(address: String, bytes: ByteArray, completed: (DiagnosticUploadResult) -> Unit): () -> Unit
}

internal class OkHttpDiagnosticBatchUploader : DiagnosticBatchUploader {
    private val client = OkHttpClient.Builder().callTimeout(10, TimeUnit.SECONDS)
        .followRedirects(false).followSslRedirects(false).retryOnConnectionFailure(false).build()

    override fun upload(address: String, bytes: ByteArray, completed: (DiagnosticUploadResult) -> Unit): () -> Unit {
        val request = runCatching {
            Request.Builder().url(serverHttpUrl(address, "/diagnostics"))
                .post(bytes.toRequestBody("application/json".toMediaType())).build()
        }.getOrElse {
            completed(DiagnosticUploadResult(400))
            return {}
        }
        val call = client.newCall(request)
        call.enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) = completed(DiagnosticUploadResult(0))

            override fun onResponse(call: Call, response: Response) {
                val result = response.use {
                    val retry = it.header("Retry-After")
                    val retryMs = retry?.toLongOrNull()?.coerceIn(0, Long.MAX_VALUE / 1000)?.times(1000)
                        ?: runCatching {
                            java.time.ZonedDateTime.parse(retry, java.time.format.DateTimeFormatter.RFC_1123_DATE_TIME)
                                .toInstant().toEpochMilli() - System.currentTimeMillis()
                        }.getOrDefault(0).coerceAtLeast(0)
                    val receipt = if (it.isSuccessful) runCatching {
                        val source = it.body?.source() ?: return@runCatching null
                        if (source.request(1025)) return@runCatching null
                        Json.parseToJsonElement(source.readUtf8()).jsonObject["report_id"]?.jsonPrimitive?.content
                    }.getOrNull() else null
                    DiagnosticUploadResult(it.code, receipt, retryMs)
                }
                completed(result)
            }
        })
        return { call.cancel() }
    }
}

internal class DiagnosticSession(
    private var address: String,
    private val version: String = "${BuildConfig.VERSION_NAME}+${BuildConfig.VERSION_CODE}",
    private val uploader: DiagnosticBatchUploader = OkHttpDiagnosticBatchUploader(),
    private val nowMs: () -> Long = SystemClock::elapsedRealtime,
    private val wallMs: () -> Long = System::currentTimeMillis,
    private val jitter: () -> Long = { kotlin.random.Random.nextLong(251) },
    private val changed: (Boolean, Boolean) -> Unit = { _, _ -> },
) {
    private data class Entry(val seq: Long, val json: String, val bytes: Int)
    private data class Packet(val id: String, val body: ByteArray)
    private class Attempt(val generation: Long, val packet: Packet) {
        var cancel: () -> Unit = {}
        var canceled = false
    }

    private val queue = ArrayDeque<Entry>()
    private val priorityQueue = ArrayDeque<Entry>()
    private var queueBytes = 0
    private var packet: Packet? = null
    private var attempt: Attempt? = null
    private var enabled = false
    private var expiresAtMs: Long? = null
    private var busy = false
    private var generation = 0L
    private var sessionId = ""
    private var originMs = 0L
    private var createdAtMs = 0L
    private var sequence = 0L
    private var lastOffset = 0L
    private var dropped = 0L
    private var idleSinceMs = 0L
    private var retryAtMs = 0L
    private var failures = 0
    private var suspended = false
    private var lastError = ""
    private var lastErrorAt = 0L

    @Synchronized
    fun setEnabled(value: Boolean, expiresAtMs: Long? = null) {
        expireIfNeeded()
        this.expiresAtMs = if (value) expiresAtMs else null
        changeEnabled(value)
    }

    private fun expireIfNeeded() {
        if (expiresAtMs?.let { nowMs() >= it } == true) {
            expiresAtMs = null
            changeEnabled(false)
        }
    }

    private fun changeEnabled(value: Boolean) {
        if (enabled == value) return
        generation++
        cancelUpload()
        enabled = value
        queue.clear(); priorityQueue.clear(); queueBytes = 0; packet = null
        sequence = 0; lastOffset = 0; dropped = 0; failures = 0; retryAtMs = 0; suspended = false; lastError = ""
        if (value) {
            sessionId = UUID.randomUUID().toString()
            originMs = nowMs(); idleSinceMs = originMs; createdAtMs = wallMs()
            record("session_started")
        }
        notifyState()
    }

    @Synchronized
    fun changeAddress(value: String) {
        if (value == address) return
        setEnabled(false)
        address = value
    }

    @Synchronized
    fun voiceBusy(value: Boolean) {
        if (busy == value) return
        busy = value
        if (value) cancelUpload() else idleSinceMs = nowMs()
    }

    @Synchronized
    fun record(event: String, values: Map<String, Any> = emptyMap()) {
        expireIfNeeded()
        val priority = event in CONNECTION_EVENTS
        if (!enabled || (!priority && event !in EVENTS) || values.size > 16 ||
            !values.all { (key, value) -> safeValue(key, value, priority) }) return
        val offset = (nowMs() - originMs).coerceAtLeast(lastOffset)
        val fields = buildJsonObject {
            values.forEach { (key, value) ->
                when (value) {
                    is String -> put(key, value)
                    is Boolean -> put(key, value)
                    is Number -> put(key, value.toLong())
                }
            }
        }
        if (event == "error") {
            val key = fields.toString()
            if (key == lastError && offset - lastErrorAt < 1000) { dropped++; return }
            lastError = key; lastErrorAt = offset
        }
        val json = buildJsonObject {
            put("seq", sequence); put("offsetMs", offset); put("event", event); put("values", fields)
        }.toString()
        val entry = Entry(sequence++, json, json.toByteArray(Charsets.UTF_8).size)
        lastOffset = offset
        (if (priority) priorityQueue else queue).addLast(entry)
        queueBytes += entry.bytes
        trim()
        notifyState()
    }

    fun snapshot(): String {
        // Entries already contain immutable JSON. Voice must not wait for export formatting.
        val (header, inFlight, events) = synchronized(this) {
            Triple(buildJsonObject {
                put("enabled", enabled); put("pending", pending()); put("droppedEvents", dropped)
                put("sessionId", if (enabled) JsonPrimitive(sessionId) else JsonNull)
                put("createdAtMs", if (enabled) JsonPrimitive(createdAtMs) else JsonNull)
            }.toString().dropLast(1), packet?.body?.toString(Charsets.UTF_8) ?: "null", (queue + priorityQueue).sortedBy { it.seq })
        }
        return buildString {
            append(header); append(",\"inFlight\":"); append(inFlight); append(",\"events\":[")
            events.joinTo(this, separator = ",") { it.json }
            append("]}")
        }
    }

    // Called by a diagnostics worker, never by capture/playback or under the PTT lock.
    @Synchronized
    fun pump() {
        expireIfNeeded()
        if (!enabled || busy || suspended || attempt != null || !pending()
            || nowMs() < maxOf(idleSinceMs + DIAGNOSTIC_IDLE_MS, retryAtMs)) return
        val batch = packet ?: prepare()
        val current = Attempt(generation, batch)
        attempt = current
        val cancel = uploader.upload(address, batch.body) { result -> complete(current, batch, result) }
        current.cancel = cancel
        if (current.canceled || attempt !== current) cancel()
    }

    @Synchronized
    internal fun sizeBytes(): Int = queueBytes + (packet?.body?.size ?: 0) +
        (attempt?.packet?.takeIf { it !== packet }?.body?.size ?: 0)

    private fun pending(): Boolean = packet != null || queue.isNotEmpty() || priorityQueue.isNotEmpty()
    private fun notifyState() { changed(enabled, pending()) }
    private fun cancelUpload() { attempt?.let { it.canceled = true; it.cancel() } }
    private fun trim() {
        while (sizeBytes() > DIAGNOSTIC_BUFFER_BYTES && (queue.isNotEmpty() || priorityQueue.isNotEmpty())) {
            queueBytes -= (queue.pollFirst() ?: priorityQueue.removeFirst()).bytes
            dropped++
        }
    }

    private fun prepare(): Packet {
        val id = UUID.randomUUID().toString()
        val header = buildJsonObject {
            put("schemaVersion", 2); put("sessionId", sessionId); put("batchId", id)
            put("platform", "android")
            put("appVersion", version.takeIf { it.matches(Regex("[A-Za-z0-9.+_-]{1,40}")) } ?: "unknown")
            put("createdAtMs", createdAtMs); put("droppedEvents", dropped)
        }.toString().dropLast(1) + ",\"events\":["
        var bytes = header.toByteArray(Charsets.UTF_8).size + 2
        val selected = ArrayList<Entry>()
        for (source in listOf(priorityQueue, queue)) {
            while (source.isNotEmpty() && selected.size < 256) {
                val entry = source.first
                val extra = entry.bytes + if (selected.isEmpty()) 0 else 1
                if (bytes + extra > DIAGNOSTIC_BATCH_BYTES) break
                selected.add(source.removeFirst())
                bytes += extra
                queueBytes -= entry.bytes
            }
        }
        val batch = Packet(id, (header + selected.sortedBy { it.seq }.joinToString(",") { it.json } + "]}").toByteArray(Charsets.UTF_8))
        packet = batch
        trim()
        return batch
    }

    @Synchronized
    private fun complete(current: Attempt, batch: Packet, result: DiagnosticUploadResult) {
        if (attempt !== current) return
        attempt = null
        if (generation != current.generation || current.canceled || !enabled) return
        when {
            result.status in 200..299 && result.receipt == batch.id -> { packet = null; failures = 0; retryAtMs = 0 }
            result.status == 0 || result.status == 429 || result.status >= 500 -> {
                retryAtMs = nowMs() + maxOf(result.retryMs, minOf(60_000L, 1000L shl failures.coerceAtMost(6)) + jitter())
                failures++
            }
            else -> suspended = true
        }
        notifyState()
    }

    private companion object {
        val EVENTS = setOf("session_started", "user_action", "state_changed", "transmission_started",
            "transmission_finished", "playback_started", "playback_finished", "recovery_started",
            "recovery_finished", "error", "device_changed", "permission_result")
        val CODES = setOf("connect", "disconnect", "ptt_press", "ptt_release", "microphone", "playback",
            "offline", "connecting", "connected", "reconnecting", "error", "idle", "requesting", "transmitting",
            "ending", "off", "preparing", "ready", "accepted", "rejected", "interrupted", "failed", "blocked",
            "granted", "denied", "phone", "headset", "bluetooth", "unknown", "network", "timeout", "queue_full",
            "handler", "encoder", "protocol", "recovery", "settings", "power")
        val NUMERIC = setOf("stream", "count", "rttMs", "grantMs", "lostFrames", "queueFrames", "queueBytes",
            "durationMs", "frames", "retries", "participants", "retainedPackets")
        val CONNECTION_EVENTS = setOf("transport", "send", "clock")
        val CONNECTION_CODES = mapOf(
            "action" to setOf("retry", "close", "throw", "refuse", "receive", "complete", "select", "invalid"),
            "kind" to setOf("resume", "resume_rejected", "join", "join_echo", "join_echo_bot", "late_pong",
                "pong", "clock_value", "clock_backward"),
            "reason" to setOf("pong_timeout", "websocket_error", "websocket_close", "open_timeout",
                "snapshot_timeout", "send_failed", "queue_full", "clock", "protocol", "invalid_snapshot",
                "invalid_token", "expired", "stale_generation", "not_joined"),
        )
        val CONNECTION_NUMERIC = setOf("generation", "operation", "pingSent", "waitMs", "timestamp", "rtt", "code", "stream")
        fun safeValue(key: String, value: Any, priority: Boolean): Boolean = if (priority) {
            CONNECTION_CODES[key]?.let { value is String && value in it }
                ?: (key in CONNECTION_NUMERIC && safeNumber(value))
        } else when (key) {
            "action", "state", "result", "reason", "route" -> value is String && value in CODES
            in NUMERIC -> safeNumber(value)
            "receiving", "playbackBlocked", "available" -> value is Boolean
            else -> false
        }
        fun safeNumber(value: Any) =
            (value is Int || value is Long) && (value as Number).toLong() in 0..9_007_199_254_740_991L
    }
}
