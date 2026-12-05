// Owns retained uplink and completion state under the ChannelViewModel transition lock.
// Time and transport generations are inputs; this component never schedules or sends work.
package app.zenptt

// Captured by asynchronous stop callbacks so a cleared/replaced completion cannot be sealed.
internal class OutgoingCompletionToken

private class PendingFinalSequence {
    val token = OutgoingCompletionToken()
    var count: Long? = null
    var expiresAtMs: Long? = null
    var terminal: ControlEvent.PttEnded? = null
    var interrupted = false
    var interruptionSignaled = false
    var capacityWarningSignaled = false
    var releaseSignaled = false
    var floorReleased = false
    var lastEndAtMs: Long? = null
    var lastEndGeneration: Long? = null
}

internal data class OutgoingRelease(val interrupted: Boolean, val signalInterruption: Boolean)

internal data class OutgoingCompletion(
    val event: ControlEvent.PttEnded,
    val expectedFinal: Long,
    val interrupted: Boolean,
    val interruptionSignaled: Boolean,
    val releaseSignaled: Boolean,
) {
    val finalMismatch: Boolean get() = event.finalNextSequence != expectedFinal
}

internal class OutgoingTransmissionState {
    private val audio = OutgoingAudioStore()
    private val pending = linkedMapOf<String, PendingFinalSequence>()
    private var replaying = false
    private var policy = AudioPolicy.Default

    val lastAcknowledgedBurstId: String? get() = audio.lastAcknowledgedBurstId
    val lastAcknowledgedNextSequence: Long get() = audio.lastAcknowledgedNextSequence
    val retransmittedFrameCount: Long get() = audio.retransmittedFrameCount

    fun hasPendingCompletion(): Boolean = pending.isNotEmpty()
    fun hasTerminal(): Boolean = pending.values.any { it.terminal != null }
    fun contains(burstId: String): Boolean = audio.burst(burstId) != null
    fun pendingEnd(burstId: String): OutgoingCompletionToken? =
        pending[burstId]?.takeIf { it.terminal == null }?.token
    fun frameCount(): Int = audio.frameCount()
    fun oldestUnacknowledgedAgeMs(nowMs: Long): Long = audio.oldestUnacknowledgedAgeMs(nowMs)
    fun remainingBurstDurationMs(burstId: String, nowMs: Long): Long? =
        audio.remainingBurstDurationMs(burstId, nowMs)

    fun configure(policy: AudioPolicy, generation: Long, resuming: Boolean) {
        this.policy = policy
        audio.configure(policy)
        replaying = resuming
    }

    fun restoreFloor(floor: FloorSnapshot?) {
        pending.keys.forEach { id ->
            val burst = audio.burst(id) ?: return@forEach
            if (floor?.owned == true && floor.burstId == id) {
                burst.grant?.let { grant ->
                    require(floor.grantedAtMs == grant.grantedAtMs && floor.burstDeadlineMs == grant.burstDeadlineMs)
                    burst.updateGrant(grant.copy(leaseExpiresAtMs = floor.leaseExpiresAtMs))
                }
            } else burst.release()
        }
    }

    fun beginReplay() { replaying = true }

    fun start(burstId: String, nowMs: Long, grant: ControlEvent.PttGranted? = null) {
        audio.start(burstId, nowMs, grant)
        pending.getOrPut(burstId) { PendingFinalSequence() }
    }

    fun add(burstId: String, packet: ByteArray, nowMs: Long): Boolean {
        if (audio.burst(burstId)?.finalNextSequence != null) return false
        val frame = audio.add(burstId, packet, nowMs) ?: return false
        DetailedTrace.emit(TraceEvent.Produced) { TraceFacts(alias = alias(burstId), first = frame.sequence, time = frame.capturedAtMs, count = 1, bytes = packet.size.toLong()) }
        V5CaptureTrace.emit("outgoing_first_enqueue") {
            mapOf("burst_id" to burstId, "sequence" to frame.sequence,
                "packet_sha256" to V5CaptureTrace.packetHash(packet))
        }
        return true
    }

    fun acknowledge(burstId: String, nextSequence: Long, generation: Long, nowMs: Long, lease: Long?) {
        audio.acknowledge(burstId, nextSequence, lease)
    }

    fun reject(event: ControlEvent.AudioRejected): OutgoingRelease? {
        audio.reject(event.burstId, event.firstSequence, event.nextSequence, event.reason)
        if (event.reason !in setOf("unknown_burst", "invalid_range")) return null
        val completion = pending[event.burstId]?.takeIf { it.terminal == null } ?: return null
        val signal = !completion.interruptionSignaled
        completion.interrupted = true
        completion.interruptionSignaled = true
        return OutgoingRelease(interrupted = true, signalInterruption = signal)
    }

    fun takeCapacityWarning(burstId: String): Boolean {
        val completion = pending[burstId]?.takeIf { it.terminal == null } ?: return false
        if (completion.capacityWarningSignaled) return false
        completion.capacityWarningSignaled = true
        return true
    }

    fun finish(burstId: String, interrupted: Boolean, nowMs: Long, horizonMs: Long): OutgoingCompletionToken? {
        val final = audio.finish(burstId)
        if (final != null) {
            DetailedTrace.emit(TraceEvent.FinalSequence) { TraceFacts(alias = alias(burstId), next = final) }
            V5CaptureTrace.emit("producer_final_frozen") {
                mapOf("burst_id" to burstId, "final_next_sequence" to final)
            }
            val completion = pending.getOrPut(burstId) { PendingFinalSequence() }
            if (completion.count == null) {
                completion.count = final
                completion.expiresAtMs = nowMs + horizonMs + policy.resumeWindowMs
            }
            completion.interrupted = completion.interrupted || interrupted
            completion.interruptionSignaled = completion.interruptionSignaled || interrupted
        }
        return pending[burstId]?.token
    }

    fun ended(event: ControlEvent.PttEnded): Boolean {
        val completion = pending[event.burstId]?.takeIf { it.terminal == null } ?: return false
        val grant = audio.burst(event.burstId)?.grant
        if (grant != null && (event.requestId != grant.requestId || event.burstIndex != grant.burstIndex)) return false
        if (event.releaseReason != "released") completion.interrupted = true
        audio.burst(event.burstId)?.release()
        if (event.state == "sealed") completion.terminal = event
        if (event.state == "draining") completion.floorReleased = true
        return true
    }

    fun takeRelease(burstId: String, token: OutgoingCompletionToken): OutgoingRelease? {
        val completion = pending[burstId]?.takeIf { it.token === token } ?: return null
        if (completion.count == null ||
            !completion.floorReleased || completion.releaseSignaled) return null
        completion.releaseSignaled = true
        val signal = completion.interrupted && !completion.interruptionSignaled
        if (completion.interrupted) completion.interruptionSignaled = true
        return OutgoingRelease(completion.interrupted, signal)
    }

    fun sealCompleted(burstId: String, token: OutgoingCompletionToken): OutgoingCompletion? {
        val completion = pending[burstId]?.takeIf { it.token === token } ?: return null
        val expectedFinal = completion.count ?: return null
        val event = completion.terminal ?: return null
        val result = OutgoingCompletion(
            event, expectedFinal,
            completion.interrupted || event.finalNextSequence != expectedFinal || event.result != "complete",
            completion.interruptionSignaled, completion.releaseSignaled,
        )
        pending.remove(burstId)
        audio.seal(burstId)
        return result
    }

    fun completionExpired(nowMs: Long): Boolean = pending.values.any {
        it.terminal == null && it.expiresAtMs?.let { end -> nowMs > end } == true
    }

    fun pendingSkips(nowMs: Long): List<PendingUplinkSkip> = audio.pendingSkips(nowMs)
    fun producerAllowed(burstId: String, nowMs: Long): Boolean = audio.burst(burstId)?.producerAllowed(nowMs) == true

    fun nextRange(nowMs: Long, generation: Long): OutgoingRange? = audio.nextRange(
        nowMs, generation,
        if (replaying) AudioFrameCodec.MAX_FRAMES_PER_MESSAGE else policy.groupFrames,
    )

    fun rangeStillSendable(range: OutgoingRange, nowMs: Long, generation: Long): Boolean {
        val current = nextRange(nowMs, generation) ?: return false
        return current.burstId == range.burstId && current.firstSequence == range.firstSequence &&
            current.packets.size == range.packets.size && current.sourceTimestampsMs == range.sourceTimestampsMs
    }

    fun needsFreshFrames(range: OutgoingRange): Boolean =
        !replaying && !range.retransmit && audio.burst(range.burstId)?.finalNextSequence == null &&
            range.packets.size < policy.groupFrames && !audio.byteLimited(range)

    fun markRangeSent(range: OutgoingRange, generation: Long, nowMs: Long) {
        audio.markRangeSent(range, generation, nowMs)
    }

    fun sendableEnds(nowMs: Long, generation: Long): List<PendingBurstEnd> {
        if (replaying && audio.nextRange(nowMs, generation) == null) replaying = false
        pending.forEach { (burstId, completion) ->
            if (completion.terminal == null && completion.lastEndGeneration == generation &&
                completion.lastEndAtMs?.let { nowMs - it >= BURST_END_RETRY_MS } == true) {
                audio.burst(burstId)?.endSentGeneration = null
            }
        }
        return audio.sendableEnds(generation).filter { pending[it.burstId]?.terminal == null }
    }

    fun markEndSent(burstId: String, generation: Long, nowMs: Long) {
        audio.markEndSent(burstId, generation)
        pending[burstId]?.let {
            it.lastEndAtMs = nowMs
            it.lastEndGeneration = generation
        }
    }

    fun hasPendingEnds(generation: Long): Boolean = audio.pendingEnds(generation).isNotEmpty()

    fun clear() {
        audio.clear()
        pending.clear()
        replaying = false
    }

    private companion object {
        const val BURST_END_RETRY_MS = 1_000L
    }
}
