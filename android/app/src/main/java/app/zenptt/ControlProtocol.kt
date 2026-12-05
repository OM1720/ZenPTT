// Encodes v5 client controls and validates incoming messages against the wire catalog before typed dispatch.
package app.zenptt

import java.math.BigDecimal
import java.util.UUID
import kotlinx.serialization.json.*

const val ECHO_CHANNEL = "ECHO"
fun isEchoChannel(channel: String?): Boolean = channel == ECHO_CHANNEL
private const val SAFE = AudioFrameCodec.MAX_SAFE_INTEGER
private const val SEQUENCE = AudioFrameCodec.MAX_SEQUENCE
private const val FRAME_MS = AudioConstants.FRAME_DURATION_MS
private const val BASELINE_AUDIO_LIFETIME_MS = 5_000L
private const val BASELINE_GROUP_FRAMES = 3
private const val BASELINE_LEASE_AND_RESUME_MS = 3_000L
private const val ANDROID_SLEEP_RESUME_WINDOW_MS = 30_000L
private const val ANDROID_SLEEP_PING_INTERVAL_MS = 1_000L
private const val BASELINE_MAX_BURST_MS = 60_000
private const val BASELINE_BURST_FRAMES = BASELINE_MAX_BURST_MS / FRAME_MS
internal const val RECEIVE_IDENTITY_CAPACITY = 2 * BASELINE_BURST_FRAMES

data class AudioPolicy(
    val audioLifetimeMs: Long,
    val groupFrames: Int,
    val initialLeaseMs: Long,
    val activeLeaseMs: Long,
    val maxBurstMs: Long,
    val resumeWindowMs: Long,
) {
    init {
        require(listOf(audioLifetimeMs, initialLeaseMs, activeLeaseMs, maxBurstMs, resumeWindowMs).all { it in 1..SAFE })
        require(groupFrames in 1..50 && groupWaitMs < audioLifetimeMs)
        require(maxBurstMs % FRAME_MS == 0L && maxFrames in 1..SEQUENCE)
        require(initialLeaseMs > groupFrames * FRAME_MS && activeLeaseMs > groupFrames * FRAME_MS)
    }
    val groupWaitMs: Long get() = (groupFrames - 1L) * FRAME_MS
    val maxFrames: Long get() = maxBurstMs / FRAME_MS
    val pingIntervalMs: Long get() =
        if (resumeWindowMs == ANDROID_SLEEP_RESUME_WINDOW_MS) ANDROID_SLEEP_PING_INTERVAL_MS
        else (resumeWindowMs + 5) / 6
    val pongTimeoutMs: Long get() = (resumeWindowMs + 2) / 3
    val recoveryFrames: Int get() = BASELINE_BURST_FRAMES
    val receiveFifoFrames: Int get() = minOf(maxFrames, RECEIVE_IDENTITY_CAPACITY.toLong()).toInt()
    val fairAgeMs: Long get() = audioLifetimeMs / 10
    val poorAgeMs: Long get() = audioLifetimeMs / 5
    companion object {
        val Default = AudioPolicy(
            BASELINE_AUDIO_LIFETIME_MS,
            BASELINE_GROUP_FRAMES,
            BASELINE_LEASE_AND_RESUME_MS,
            BASELINE_LEASE_AND_RESUME_MS,
            BASELINE_MAX_BURST_MS.toLong(),
            BASELINE_LEASE_AND_RESUME_MS,
        )
    }
}

data class FloorSnapshot(val burstId: String, val burstIndex: Long, val owned: Boolean,
    val grantedAtMs: Long, val leaseExpiresAtMs: Long, val burstDeadlineMs: Long)
data class SessionSnapshot(
    val channel: String, val memberId: String, val resumeToken: String, val generation: Int,
    val channelIncarnationId: String, val revision: Long, val participantCount: Long,
    val eligibleFromIndex: Long, val nextBurstIndex: Long, val audioPolicy: AudioPolicy,
    val floor: FloorSnapshot?, val lastRequestSeq: Long,
)
data class AudioSequenceRange(val firstSequence: Long, val count: Long) {
    val nextSequence: Long get() = firstSequence + count
}

sealed interface ControlEvent {
    data class Snapshot(val session: SessionSnapshot) : ControlEvent
    data class ResumeRejected(val reason: String) : ControlEvent
    data class ChannelState(val revision: Long, val participantCount: Long, val nextBurstIndex: Long, val floor: FloorSnapshot?) : ControlEvent
    data class PttGranted(val requestId: String, val burstId: String, val burstIndex: Long,
        val grantedAtMs: Long, val leaseExpiresAtMs: Long, val burstDeadlineMs: Long,
        val clockOffsetMs: Long, val clockErrorMs: Long) : ControlEvent
    data class PttDenied(val requestId: String, val reason: String) : ControlEvent
    data class UplinkAck(val burstId: String, val nextSequence: Long, val leaseExpiresAtMs: Long?) : ControlEvent
    data class AudioRejected(val burstId: String, val firstSequence: Long, val nextSequence: Long, val reason: String) : ControlEvent
    data class BurstStarted(val burstId: String, val burstIndex: Long) : ControlEvent
    data class BurstReleased(val burstId: String, val burstIndex: Long, val reason: String, val releasedAtMs: Long, val drainUntilMs: Long) : ControlEvent
    data class BurstGaps(val burstId: String, val burstIndex: Long, val ranges: List<AudioSequenceRange>, val reason: String) : ControlEvent
    data class BurstSealed(val burstId: String, val burstIndex: Long, val finalNextSequence: Long?, val result: String, val resolvedNextSequence: Long) : ControlEvent
    data class ListenReset(val burstIndex: Long, val nextSequence: Long, val reason: String) : ControlEvent
    data class PttEnded(val burstId: String, val burstIndex: Long, val state: String, val releaseReason: String,
        val finalNextSequence: Long?, val requestId: String, val result: String?, val resolvedNextSequence: Long,
        val releasedAtMs: Long, val drainUntilMs: Long, val sealedAtMs: Long?, val resultExpiresAtMs: Long?) : ControlEvent
    data class Pong(val id: Int, val clientSendMs: Long, val serverReceiveMs: Long, val serverSendMs: Long) : ControlEvent
    data class Error(val code: String, val message: String) : ControlEvent
}

object ControlProtocol {
    private fun fields(value: String) = value.split(' ').filter { it.isNotEmpty() }.toSet() + "type"
    private val clientFields = mapOf(
        "join" to "channel", "join_echo" to "", "join_echo_bot" to "ticket",
        "resume" to "resume_token generation", "listen" to "burst_index next_sequence",
        "ping" to "id client_send_ms", "ptt_request" to "request_seq clock_sample",
        "ptt_cancel" to "request_seq", "uplink_skip" to "burst_id next_sequence",
        "burst_end" to "burst_id final_next_sequence", "disconnect" to "",
    ).mapValues { fields(it.value) }
    private val serverFields = mapOf(
        "snapshot" to "channel member_id resume_token generation channel_incarnation_id revision participant_count eligible_from_index next_burst_index audio_policy last_request_seq floor",
        "channel_state" to "revision participant_count next_burst_index floor", "resume_rejected" to "reason",
        "pong" to "id client_send_ms server_receive_ms server_send_ms",
        "ptt_granted" to "request_seq burst_id burst_index granted_at_ms lease_expires_at_ms burst_deadline_ms clock_offset_ms clock_error_ms",
        "ptt_denied" to "request_seq reason", "uplink_ack" to "burst_id next_sequence lease_expires_at_ms",
        "audio_rejected" to "burst_id first_sequence next_sequence reason", "burst_started" to "burst_id burst_index",
        "burst_released" to "burst_id burst_index reason released_at_ms drain_until_ms",
        "burst_gaps" to "burst_id burst_index reason ranges",
        "burst_sealed" to "burst_id burst_index result final_next_sequence resolved_next_sequence",
        "listen_reset" to "burst_index next_sequence reason",
        "ptt_ended" to "request_seq burst_id burst_index state release_reason result final_next_sequence resolved_next_sequence released_at_ms drain_until_ms sealed_at_ms result_expires_at_ms",
        "error" to "code message",
    ).mapValues { fields(it.value) }
    private val releases = setOf("released", "canceled", "lease_expired", "duration_limit", "member_left")
    private val results = setOf("complete", "partial", "end_missing", "canceled", "session_lost")
    private val reasons = mapOf(
        "resume_rejected" to setOf("invalid_token", "expired", "stale_generation"),
        "ptt_denied" to setOf("channel_busy", "invalid_state", "server_busy", "clock_sync_required", "result_unavailable"),
        "audio_rejected" to setOf("unknown_burst", "expired", "invalid_range", "payload_mismatch", "invalid_timestamp", "server_busy"),
        "burst_released" to releases, "burst_gaps" to setOf("not_received", "expired"),
        "listen_reset" to setOf("expired", "not_eligible", "invalid_cursor"),
    )
    private val errors = mapOf("invalid_message" to "Invalid message", "invalid_channel" to "Invalid channel",
        "channel_full" to "Channel is full", "not_joined" to "Join a channel first",
        "invalid_state" to "Action is not available", "server_busy" to "Server is busy", "internal_error" to "Server error")
    private val policyKeys = setOf("audio_lifetime_ms", "group_frames", "initial_lease_ms", "active_lease_ms", "max_burst_ms", "resume_window_ms")

    fun join(channel: String) = message("join") { put("channel", channel) }
    fun joinEcho() = message("join_echo") {}
    fun resume(token: String, generation: Int) = message("resume") { put("resume_token", token); put("generation", generation) }
    fun listen(index: Long, sequence: Long) = message("listen") { put("burst_index", index); put("next_sequence", sequence) }
    fun pttRequest(requestId: String, sampleId: Int, clientReceiveMs: Long) = message("ptt_request") {
        put("request_seq", requestId.toLong()); putJsonObject("clock_sample") { put("id", sampleId); put("client_receive_ms", clientReceiveMs) }
    }
    fun pttCancel(requestId: String) = message("ptt_cancel") { put("request_seq", requestId.toLong()) }
    fun uplinkSkip(burstId: String, nextSequence: Long) = message("uplink_skip") { put("burst_id", burstId); put("next_sequence", nextSequence) }
    fun burstEnd(burstId: String, finalNextSequence: Long) = message("burst_end") { put("burst_id", burstId); put("final_next_sequence", finalNextSequence) }
    fun ping(id: Int, sentAtMs: Long) = message("ping") { put("id", id); put("client_send_ms", sentAtMs) }
    fun disconnect() = message("disconnect") {}
    private fun message(type: String, content: JsonObjectBuilder.() -> Unit): String = buildJsonObject {
        put("type", type); content()
    }.toString().also { validateRaw(it, client = true) }

    fun validateRaw(raw: String, client: Boolean = false): JsonObject {
        require(raw.toByteArray(Charsets.UTF_8).size <= AudioFrameCodec.MAX_MESSAGE_BYTES)
        val value = UniqueJson(raw).parse() as? JsonObject ?: error("Invalid control")
        val kind = value.s("type")
        require(value.keys == (if (client) clientFields else serverFields)[kind])
        value.forEach { (name, item) ->
            val nullable = !client && (name in setOf("floor", "final_next_sequence") ||
                (kind == "uplink_ack" && name == "lease_expires_at_ms") ||
                (kind == "ptt_ended" && name in setOf("result", "sealed_at_ms", "result_expires_at_ms")))
            if (item == JsonNull && nullable) return@forEach
            when {
                name == "type" -> Unit
                !client && name == "channel" -> require(InputValidator.channelCode(value.s(name)) == value.s(name))
                name in setOf("channel", "resume_token", "ticket") -> require(value.s(name).codePointCount(0, value.s(name).length) in 1..256)
                name in setOf("burst_id", "member_id", "channel_incarnation_id") -> require(UUID.fromString(value.s(name)).toString() == value.s(name))
                name == "generation" -> value.n(name, if (client) 2 else 1, Int.MAX_VALUE.toLong())
                name in setOf("burst_index", "eligible_from_index", "next_burst_index", "id") -> value.n(name, 0, Int.MAX_VALUE.toLong())
                name in setOf("first_sequence", "next_sequence", "final_next_sequence", "resolved_next_sequence") -> value.n(name, 0, SEQUENCE)
                name in setOf("request_seq", "participant_count") -> value.n(name, 1)
                name == "clock_offset_ms" -> value.n(name, -SAFE)
                name.endsWith("_ms") || name in setOf("revision", "last_request_seq") -> value.n(name)
                name == "reason" -> require(value.s(name) in reasons.getValue(kind))
                name == "release_reason" -> require(value.s(name) in releases)
                name == "result" -> require(value.s(name) in results)
                name == "state" -> require(value.s(name) in setOf("draining", "sealed"))
                name == "audio_policy" -> policy(item.jsonObject)
                name == "floor" -> floor(item)
                name == "clock_sample" -> item.jsonObject.let { sample ->
                    require(sample.keys == setOf("id", "client_receive_ms"))
                    sample.n("id", 0, Int.MAX_VALUE.toLong()); sample.n("client_receive_ms")
                }
                name == "ranges" -> ranges(item)
                name in setOf("code", "message") -> value.s(name)
                else -> error("Unknown field")
            }
        }
        if (kind == "error") require(errors[value.s("code")] == value.s("message"))
        if (kind == "audio_rejected") require(value.n("first_sequence") <= value.n("next_sequence"))
        if (kind == "ptt_ended") {
            val terminal = listOf("result", "sealed_at_ms", "result_expires_at_ms").map { value[it] != JsonNull }
            require(if (value.s("state") == "sealed") terminal.all { it } else terminal.none { it })
        }
        if (kind in setOf("ptt_ended", "burst_sealed")) {
            val final = value.nullN("final_next_sequence")
            val resolved = value.n("resolved_next_sequence")
            val sealed = kind == "burst_sealed" || value.s("state") == "sealed"
            require(final == null || (resolved <= final && (!sealed || resolved == final)))
        }
        return value
    }

    fun parse(text: String): ControlEvent {
        val v = validateRaw(text)
        return with(v) {
            when (s("type")) {
                "snapshot" -> ControlEvent.Snapshot(SessionSnapshot(s("channel"), s("member_id"), s("resume_token"), n("generation").toInt(),
                    s("channel_incarnation_id"), n("revision"), n("participant_count"), n("eligible_from_index"), n("next_burst_index"),
                    policy(getValue("audio_policy").jsonObject), floor(getValue("floor")), n("last_request_seq")))
                "channel_state" -> ControlEvent.ChannelState(n("revision"), n("participant_count"), n("next_burst_index"), floor(getValue("floor")))
                "resume_rejected" -> ControlEvent.ResumeRejected(s("reason"))
                "pong" -> ControlEvent.Pong(n("id").toInt(), n("client_send_ms"), n("server_receive_ms"), n("server_send_ms"))
                "ptt_granted" -> ControlEvent.PttGranted(n("request_seq").toString(), s("burst_id"), n("burst_index"), n("granted_at_ms"), n("lease_expires_at_ms"), n("burst_deadline_ms"), n("clock_offset_ms", -SAFE), n("clock_error_ms"))
                "ptt_denied" -> ControlEvent.PttDenied(n("request_seq").toString(), s("reason"))
                "uplink_ack" -> ControlEvent.UplinkAck(s("burst_id"), n("next_sequence"), nullN("lease_expires_at_ms"))
                "audio_rejected" -> ControlEvent.AudioRejected(s("burst_id"), n("first_sequence"), n("next_sequence"), s("reason"))
                "burst_started" -> ControlEvent.BurstStarted(s("burst_id"), n("burst_index"))
                "burst_released" -> ControlEvent.BurstReleased(s("burst_id"), n("burst_index"), s("reason"), n("released_at_ms"), n("drain_until_ms"))
                "burst_gaps" -> ControlEvent.BurstGaps(s("burst_id"), n("burst_index"), ranges(getValue("ranges")), s("reason"))
                "burst_sealed" -> ControlEvent.BurstSealed(s("burst_id"), n("burst_index"), nullN("final_next_sequence"), s("result"), n("resolved_next_sequence"))
                "listen_reset" -> ControlEvent.ListenReset(n("burst_index"), n("next_sequence"), s("reason"))
                "ptt_ended" -> ControlEvent.PttEnded(s("burst_id"), n("burst_index"), s("state"), s("release_reason"), nullN("final_next_sequence"),
                    n("request_seq").toString(), if (getValue("result") == JsonNull) null else s("result"), n("resolved_next_sequence"), n("released_at_ms"), n("drain_until_ms"), nullN("sealed_at_ms"), nullN("result_expires_at_ms"))
                "error" -> ControlEvent.Error(s("code"), s("message"))
                else -> error("Unknown event")
            }
        }
    }
    private fun policy(v: JsonObject): AudioPolicy {
        require(v.keys == policyKeys)
        return AudioPolicy(v.n("audio_lifetime_ms", 1), v.n("group_frames", 1, 50).toInt(), v.n("initial_lease_ms", 1),
            v.n("active_lease_ms", 1), v.n("max_burst_ms", 1), v.n("resume_window_ms", 1))
    }
    private fun floor(item: JsonElement): FloorSnapshot? {
        if (item == JsonNull) return null
        val v = item.jsonObject
        require(v.keys == setOf("burst_id", "burst_index", "owned", "granted_at_ms", "lease_expires_at_ms", "burst_deadline_ms"))
        require(UUID.fromString(v.s("burst_id")).toString() == v.s("burst_id"))
        val owned = v.getValue("owned").jsonPrimitive
        require(!owned.isString && owned.content in setOf("true", "false"))
        val grant = v.n("granted_at_ms"); val lease = v.n("lease_expires_at_ms"); val deadline = v.n("burst_deadline_ms")
        require(grant <= lease && lease <= deadline)
        return FloorSnapshot(v.s("burst_id"), v.n("burst_index", 0, Int.MAX_VALUE.toLong()), owned.boolean, grant, lease, deadline)
    }
    private fun ranges(item: JsonElement): List<AudioSequenceRange> {
        var previous = 0L
        return item.jsonArray.map { entry ->
            val v = entry.jsonObject
            require(v.keys == setOf("first_sequence", "count"))
            val first = v.n("first_sequence", 0, SEQUENCE); val count = v.n("count", 1, SEQUENCE)
            require(first >= previous && first + count <= SEQUENCE)
            previous = first + count
            AudioSequenceRange(first, count)
        }
    }
    private fun JsonObject.s(key: String): String = getValue(key).jsonPrimitive.let { require(it.isString); it.content }
    private fun JsonObject.n(key: String, min: Long = 0, max: Long = SAFE): Long = getValue(key).jsonPrimitive.let {
        require(!it.isString && it != JsonNull)
        BigDecimal(it.content).longValueExact().also { value -> require(value in min..max) }
    }
    private fun JsonObject.nullN(key: String): Long? = if (getValue(key) == JsonNull) null else n(key)
}

// JsonObject alone has already lost duplicate keys. Preserve them until validation.
private class UniqueJson(private val raw: String) {
    private var at = 0
    fun parse(): JsonElement = value(0).also { space(); require(at == raw.length) }
    private fun space() { while (at < raw.length && raw[at] in " \r\n\t") at++ }
    private fun take(c: Char) { space(); require(at < raw.length && raw[at++] == c) }
    private fun string(): JsonPrimitive {
        space(); val start = at; take('"')
        var escaped = false
        while (at < raw.length) {
            val c = raw[at++]
            if (c == '"' && !escaped) return Json.parseToJsonElement(raw.substring(start, at)).jsonPrimitive
            escaped = c == '\\' && !escaped
        }
        error("Unterminated string")
    }
    private fun value(depth: Int): JsonElement {
        require(depth < 32); space(); require(at < raw.length)
        return when (raw[at]) {
            '"' -> string()
            '{' -> {
                at++; space(); val entries = linkedMapOf<String, JsonElement>()
                if (at < raw.length && raw[at] != '}') while (true) {
                    val key = string().content; require(key !in entries); take(':'); entries[key] = value(depth + 1)
                    space(); if (at >= raw.length || raw[at] != ',') break
                    at++
                }
                take('}'); JsonObject(entries)
            }
            '[' -> {
                at++; space(); val entries = mutableListOf<JsonElement>()
                if (at < raw.length && raw[at] != ']') while (true) {
                    entries += value(depth + 1); space(); if (at >= raw.length || raw[at] != ',') break
                    at++
                }
                take(']'); JsonArray(entries)
            }
            else -> {
                val start = at
                while (at < raw.length && raw[at] !in ",]} \r\n\t") at++
                val token = raw.substring(start, at)
                require(token in setOf("null", "true", "false") || token.matches(Regex("-?(0|[1-9][0-9]*)(\\.[0-9]+)?([eE][+-]?[0-9]+)?")))
                Json.parseToJsonElement(token)
            }
        }
    }
}
