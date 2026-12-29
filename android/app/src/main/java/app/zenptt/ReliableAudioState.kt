// Retained sender bytes and independent receiver custody, under the coordinator lock.
package app.zenptt

import java.util.TreeMap
import java.security.MessageDigest

internal const val AUDIO_FRAME_ACCOUNTING_BYTES = 64
internal const val RECEIVE_BUFFER_TARGET_MS = 100

internal data class OutgoingAudioFrame(
    val sequence: Long, val packet: ByteArray, val capturedAtMs: Long, val sourceTimestampMs: Long,
    var sentGeneration: Long? = null, var sentAtMs: Long? = null,
) { val accountedBytes: Int get() = packet.size + AUDIO_FRAME_ACCOUNTING_BYTES }
internal data class OutgoingRange(
    val burstId: String, val firstSequence: Long, val packets: List<ByteArray>,
    val oldestCapturedAtMs: Long, val newestCapturedAtMs: Long, val retransmit: Boolean,
    val sourceTimestampsMs: List<Long>,
)
internal data class PendingBurstEnd(val burstId: String, val finalNextSequence: Long)
internal data class PendingUplinkSkip(val burstId: String, val nextSequence: Long)

internal class OutgoingBurst(val burstId: String, val createdAtMs: Long,
    val policy: AudioPolicy = AudioPolicy.Default, val grant: ControlEvent.PttGranted? = null) {
    val localBurstDeadlineMs = (grant?.burstDeadlineMs ?: (createdAtMs + policy.maxBurstMs)) -
        (grant?.clockOffsetMs ?: 0)
    private val frames = TreeMap<Long, OutgoingAudioFrame>()
    private var lastReadyMs = createdAtMs
    var nextSequence = 0L
        private set
    var finalNextSequence: Long? = null
        private set
    var endSentGeneration: Long? = null
    var acknowledgedNextSequence = 0L
        private set
    var pendingSkip = 0L
        private set
    var leaseExpiresAtMs: Long? = grant?.leaseExpiresAtMs
        private set
    private var released = false

    init {
        grant?.let {
            require(it.burstId == burstId && it.grantedAtMs + policy.maxBurstMs == it.burstDeadlineMs)
            require(it.leaseExpiresAtMs in it.grantedAtMs..it.burstDeadlineMs)
        }
    }
    fun producerAllowed(nowMs: Long): Boolean {
        if (nowMs < lastReadyMs || nowMs > AudioFrameCodec.MAX_SAFE_INTEGER) return false
        val serverNow = nowMs + (grant?.clockOffsetMs ?: 0)
        return serverNow in 0..AudioFrameCodec.MAX_SAFE_INTEGER && !released && finalNextSequence == null && nextSequence < policy.maxFrames &&
            nowMs <= localBurstDeadlineMs &&
            (leaseExpiresAtMs == null || serverNow <= leaseExpiresAtMs!!)
    }
    fun updateGrant(value: ControlEvent.PttGranted) {
        require(grant == null || grant.copy(leaseExpiresAtMs = value.leaseExpiresAtMs) == value)
        require(value.leaseExpiresAtMs <= value.burstDeadlineMs)
        if (!released) leaseExpiresAtMs = maxOf(leaseExpiresAtMs ?: 0, value.leaseExpiresAtMs)
    }
    fun add(packet: ByteArray, capturedAtMs: Long, retain: Boolean = true): OutgoingAudioFrame {
        check(finalNextSequence == null && nextSequence < policy.maxFrames)
        val sequence = nextSequence++ // Ready production is counted even when its local admission fails.
        require(packet.size in 1..AudioFrameCodec.MAX_OPUS_PACKET_BYTES && capturedAtMs >= lastReadyMs)
        val timestamp = capturedAtMs + (grant?.clockOffsetMs ?: 0)
        require(timestamp in 0..AudioFrameCodec.MAX_SAFE_INTEGER)
        lastReadyMs = capturedAtMs
        return OutgoingAudioFrame(sequence, if (retain) packet.copyOf() else packet, capturedAtMs, timestamp).also { if (retain) frames[it.sequence] = it }
    }
    fun finish(): Long = nextSequence.also { finalNextSequence = it }
    fun release() { released = true; leaseExpiresAtMs = null }
    fun acknowledge(next: Long, lease: Long? = leaseExpiresAtMs): Boolean {
        require(next in 0..nextSequence)
        if (lease == null) release() else if (!released) {
            require(grant == null || lease <= grant.burstDeadlineMs)
            leaseExpiresAtMs = maxOf(leaseExpiresAtMs ?: 0, lease)
        }
        if (next <= acknowledgedNextSequence) return false
        acknowledgedNextSequence = next
        frames.headMap(next, false).clear()
        if (next >= pendingSkip) pendingSkip = 0
        return true
    }
    fun reject(first: Long, next: Long, reason: String) {
        require(first in 0..next && next <= nextSequence)
        if (reason in setOf("expired", "invalid_timestamp", "unknown_burst", "invalid_range")) frames.subMap(first, true, next, false).clear()
        if (reason in setOf("unknown_burst", "invalid_range", "payload_mismatch")) release()
        if (reason == "server_busy") frames.subMap(first, true, next, false).values.forEach { it.sentGeneration = null }
    }
    fun expire(now: Long) {
        require(now >= lastReadyMs)
        val expired = frames.values.takeWhile { now - it.capturedAtMs > policy.audioLifetimeMs }
        if (expired.isNotEmpty()) {
            pendingSkip = maxOf(pendingSkip, expired.last().sequence + 1)
            DetailedTrace.emit(TraceEvent.Skip) { TraceFacts(alias = alias(burstId),
                first = expired.first().sequence, next = pendingSkip, reason = TraceReason.Expired) }
            expired.forEach { frames.remove(it.sequence) }
        }
    }
    fun rangeForGeneration(generation: Long, maxFrames: Int = AudioFrameCodec.MAX_FRAMES_PER_MESSAGE): List<OutgoingAudioFrame> {
        val first = frames.values.firstOrNull { it.sentGeneration != generation } ?: return emptyList()
        val result = mutableListOf(first)
        var bytes = AudioFrameCodec.HEADER_SIZE + AudioFrameCodec.ENTRY_SIZE + first.packet.size
        var sequence = first.sequence + 1
        while (result.size < maxFrames) {
            val frame = frames[sequence] ?: break
            if (frame.sentGeneration == generation || !AudioFrameCodec.canAppendPacket(bytes, result.size, frame.packet)) break
            result += frame; bytes += AudioFrameCodec.ENTRY_SIZE + frame.packet.size; sequence++
        }
        return result
    }
    fun byteLimited(range: OutgoingRange): Boolean {
        val next = frames[range.firstSequence + range.packets.size] ?: return false
        val bytes = AudioFrameCodec.HEADER_SIZE + range.packets.sumOf { AudioFrameCodec.ENTRY_SIZE + it.size }
        return !AudioFrameCodec.canAppendPacket(bytes, range.packets.size, next.packet)
    }
    fun hasUnsentFrames(generation: Long): Boolean = frames.values.any { it.sentGeneration != generation }
    fun markSent(values: List<OutgoingAudioFrame>, generation: Long, now: Long) { values.forEach { it.sentGeneration = generation; it.sentAtMs = now } }
    fun oldestUnacknowledgedAgeMs(now: Long): Long = frames.values.firstOrNull()?.let { now - it.capturedAtMs } ?: 0
    fun oldestSentUnacknowledgedAgeMs(generation: Long, now: Long): Long? = frames.values.filter { it.sentGeneration == generation }.mapNotNull { it.sentAtMs?.let { sent -> now - sent } }.maxOrNull()
    fun frameCount(): Int = frames.size
    fun accountedBytes(): Int = frames.values.sumOf { it.accountedBytes }
    fun remainingDurationMs(now: Long): Long = (localBurstDeadlineMs - now).coerceAtLeast(0)
}

internal class OutgoingAudioStore(private var policy: AudioPolicy = AudioPolicy.Default) {
    private val bursts = linkedMapOf<String, OutgoingBurst>()
    var retransmittedFrameCount = 0L
        private set
    var lastAcknowledgedBurstId: String? = null
        private set
    var lastAcknowledgedNextSequence = 0L
        private set
    fun start(burstId: String, nowMs: Long, grant: ControlEvent.PttGranted? = null): OutgoingBurst {
        bursts[burstId]?.let { if (grant != null) it.updateGrant(grant); return it }
        check(bursts.isEmpty())
        return OutgoingBurst(burstId, nowMs, policy, grant).also { bursts[burstId] = it }
    }
    fun burst(burstId: String): OutgoingBurst? = bursts[burstId]
    fun remainingBurstDurationMs(burstId: String, nowMs: Long): Long? = bursts[burstId]?.remainingDurationMs(nowMs)
    fun add(burstId: String, packet: ByteArray, capturedAtMs: Long): OutgoingAudioFrame? {
        val burst = bursts[burstId] ?: return null
        if (burst.finalNextSequence != null || burst.nextSequence >= policy.maxFrames) return null
        try { expire(capturedAtMs) } catch (invalidClock: IllegalArgumentException) {
            burst.add(packet, capturedAtMs, retain = false)
            throw invalidClock
        }
        // An in-flight encode may finish past B. Count that ready tail in F,
        // but never give its payload to either the fresh sender or recovery.
        val retain = capturedAtMs <= burst.localBurstDeadlineMs && frameCount() < policy.recoveryFrames
        val frame = burst.add(packet, capturedAtMs, retain)
        return frame.takeIf { retain }
    }
    fun finish(burstId: String): Long? = bursts[burstId]?.finish()
    fun pendingSkips(now: Long): List<PendingUplinkSkip> { expire(now); return bursts.values.filter { it.pendingSkip > 0 }.map { PendingUplinkSkip(it.burstId, it.pendingSkip) } }
    fun pendingEnds(generation: Long): List<PendingBurstEnd> = bursts.values.mapNotNull { b -> b.finalNextSequence?.takeIf { b.endSentGeneration != generation }?.let { PendingBurstEnd(b.burstId, it) } }
    fun sendableEnds(generation: Long): List<PendingBurstEnd> = pendingEnds(generation).filter { !bursts.getValue(it.burstId).hasUnsentFrames(generation) }
    fun markEndSent(burstId: String, generation: Long) { bursts[burstId]?.endSentGeneration = generation }
    fun nextRange(nowMs: Long, generation: Long, maxFrames: Int = AudioFrameCodec.MAX_FRAMES_PER_MESSAGE): OutgoingRange? {
        expire(nowMs)
        bursts.values.forEach { b ->
            val f = b.rangeForGeneration(generation, maxFrames)
            if (f.isNotEmpty()) return OutgoingRange(b.burstId, f.first().sequence, f.map { it.packet }, f.first().capturedAtMs, f.last().capturedAtMs,
                f.any { it.sentAtMs != null }, f.map { it.sourceTimestampMs })
        }
        return null
    }
    fun byteLimited(range: OutgoingRange): Boolean = bursts[range.burstId]?.byteLimited(range) == true
    fun markRangeSent(range: OutgoingRange, generation: Long, nowMs: Long) {
        val b = bursts[range.burstId] ?: return
        val f = b.rangeForGeneration(generation, range.packets.size)
        if (f.firstOrNull()?.sequence != range.firstSequence || f.size != range.packets.size) return
        retransmittedFrameCount += f.count { it.sentAtMs != null }
        b.markSent(f, generation, nowMs)
    }
    fun acknowledge(burstId: String, nextSequence: Long, lease: Long?): Boolean {
        val b = bursts[burstId] ?: return false
        return b.acknowledge(nextSequence, lease).also { if (it) { lastAcknowledgedBurstId = burstId; lastAcknowledgedNextSequence = b.acknowledgedNextSequence } }
    }
    fun reject(burstId: String, firstSequence: Long, nextSequence: Long, reason: String) { bursts[burstId]?.reject(firstSequence, nextSequence, reason) }
    fun seal(burstId: String) { bursts.remove(burstId) }
    fun expire(nowMs: Long) { bursts.values.forEach { it.expire(nowMs) } }
    fun configure(value: AudioPolicy) { policy = value }
    fun oldestSentUnacknowledgedAgeMs(generation: Long, nowMs: Long): Long? = bursts.values.mapNotNull { it.oldestSentUnacknowledgedAgeMs(generation, nowMs) }.maxOrNull()
    fun oldestUnacknowledgedAgeMs(nowMs: Long): Long = bursts.values.maxOfOrNull { it.oldestUnacknowledgedAgeMs(nowMs) } ?: 0
    fun frameCount(): Int = bursts.values.sumOf { it.frameCount() }
    fun accountedBytes(): Int = bursts.values.sumOf { it.accountedBytes() }
    fun clear() { bursts.clear(); retransmittedFrameCount = 0; lastAcknowledgedBurstId = null; lastAcknowledgedNextSequence = 0 }
}

internal data class IncomingAudioFrame(
    val sequence: Long, val packet: ByteArray, val receivedAtMs: Long, val timestampMs: Long,
    val custody: ReceiveCustody,
)

internal class ReceiveCustody(
    val incarnationId: String, val burstId: String, val sequence: Long,
    private val release: (String?) -> Unit,
) {
    private var settled = false
    @Synchronized fun consumed() { settle(null) }
    @Synchronized fun lost(cause: String) { settle(cause) }
    private fun settle(cause: String?) { if (!settled) { settled = true; release(cause) } }
}
data class ReceiveFailure(val phase: String, val incarnationId: String, val burstId: String,
    val firstSequence: Long, val nextSequence: Long, val cause: String)

internal sealed interface IncomingPoll {
    data class Frame(val burstId: String, val burstIndex: Long, val sequence: Long, val packet: ByteArray,
        val receivedAtMs: Long, val lastWebSocketAtMs: Long, val incarnationId: String, val custody: ReceiveCustody) : IncomingPoll {
        val playbackKey: String get() = "$incarnationId/$burstId"
    }
    data class Loss(val burstId: String, val burstIndex: Long, val firstSequence: Long, val count: Int,
        val incarnationId: String) : IncomingPoll { val playbackKey: String get() = "$incarnationId/$burstId" }
    data class BurstEnded(val burstId: String, val burstIndex: Long, val incarnationId: String) : IncomingPoll
    data object Waiting : IncomingPoll
    data object Empty : IncomingPoll
}
internal data class ListenCursor(val burstIndex: Long, val nextSequence: Long)
internal sealed interface IncomingIngestResult {
    data object Accepted : IncomingIngestResult
    data object Rejected : IncomingIngestResult
    data class Overflow(val cursor: ListenCursor, val repeated: Boolean) : IncomingIngestResult
}
private sealed interface IncomingQueued {
    val firstSequence: Long
    val nextSequence: Long
    data class Frame(val value: IncomingAudioFrame) : IncomingQueued {
        override val firstSequence get() = value.sequence
        override val nextSequence get() = value.sequence + 1
    }
    data class Gap(override val firstSequence: Long, val count: Long) : IncomingQueued {
        override val nextSequence get() = firstSequence + count
    }
}
private data class ReceiveIdentity(val timestamp: Long, val digest: ByteArray)
private data class IncomingBurst(
    val incarnationId: String, val burstId: String, val burstIndex: Long, val policy: AudioPolicy,
    val events: ArrayDeque<IncomingQueued> = ArrayDeque(),
    val identities: TreeMap<Long, ReceiveIdentity> = TreeMap(),
    var playbackSequence: Long = 0, var receivedNextSequence: Long = 0,
    var finalNextSequence: Long? = null, var sealed: Boolean = false,
    var resolvedNextSequence: Long? = null, var lastWebSocketAtMs: Long = 0, var active: Boolean = false,
)

internal class IncomingAudioStore(
    private var policy: AudioPolicy = AudioPolicy.Default,
    capacityFrames: Int? = null,
    private val onFailure: (ReceiveFailure) -> Unit = {},
    private val onCapacity: () -> Unit = {},
) {
    private val explicitCapacityFrames = capacityFrames
    private val capacityFrames get() = explicitCapacityFrames ?: policy.receiveFifoFrames
    private val burstsById = mutableMapOf<Pair<String, String>, IncomingBurst>()
    private val bursts = ArrayDeque<IncomingBurst>()
    private var incarnationId: String? = null
    private var eligibleFromIndex = 0L
    private var nextCursorIndex = 0L
    private var pendingCursor: ListenCursor? = null
    private var heldFrames = 0
    private var identityCount = 0
    private var reservedIdentities = 0L
    private var waitingIdentityReservation = 0L
    private val identityCapacity = RECEIVE_IDENTITY_CAPACITY.toLong()
    private var overflowCursor: ListenCursor? = null
    var maxFrameCount = 0
        private set

    fun initialize(channelIncarnationId: String, eligibleFromIndex: Long) {
        if (incarnationId != channelIncarnationId) {
            closeProtocol()
            incarnationId = channelIncarnationId
            this.eligibleFromIndex = eligibleFromIndex
            nextCursorIndex = eligibleFromIndex
            pendingCursor = null
            waitingIdentityReservation = 0
        } else this.eligibleFromIndex = maxOf(this.eligibleFromIndex, eligibleFromIndex)
        nextCursorIndex = maxOf(nextCursorIndex, this.eligibleFromIndex)
    }
    fun start(burstId: String, burstIndex: Long): Boolean {
        val incarnation = incarnationId ?: return false
        val key = incarnation to burstId
        if (burstIndex < maxOf(eligibleFromIndex, nextCursorIndex) || key in burstsById) return true
        require(bursts.none { it.incarnationId == incarnation && it.burstIndex >= burstIndex })
        if (bursts.size >= capacityFrames || reservedIdentities + policy.maxFrames > identityCapacity) {
            waitingIdentityReservation = policy.maxFrames
            bursts.firstOrNull()?.active = true
            onFailure(ReceiveFailure("intake_refused", incarnation, burstId, 0, 0, "metadata_capacity"))
            return false
        }
        // Reserve the complete bounded replay identity ledger before acknowledging this burst.
        reservedIdentities += policy.maxFrames
        waitingIdentityReservation = 0
        val sequence = pendingCursor?.takeIf { it.burstIndex == burstIndex }?.nextSequence ?: 0
        val burst = IncomingBurst(incarnation, burstId, burstIndex, policy, playbackSequence = sequence, receivedNextSequence = sequence)
        burstsById[key] = burst; bursts.addLast(burst)
        pendingCursor = null
        return true
    }
    private fun current(id: String): IncomingBurst? = burstsById[incarnationId to id]
    private fun identityReservation(burst: IncomingBurst): Long =
        if (burst.sealed) burst.identities.size.toLong() else burst.policy.maxFrames
    fun ingest(envelope: NetworkAudioEnvelope, receivedAtMs: Long = 0): IncomingIngestResult {
        val b = current(envelope.burstId) ?: return IncomingIngestResult.Rejected
        if (runCatching { AudioFrameCodec.validate(envelope, b.policy.maxFrames) }.isFailure ||
            envelope.direction != MediaDirection.Downlink || envelope.firstSequence > b.receivedNextSequence ||
            b.resolvedNextSequence?.let { envelope.firstSequence + envelope.opusPackets.size > it } == true) return IncomingIngestResult.Rejected
        // Validate the entire message, including old transferred frames, before reserving any prefix.
        val identities = envelope.opusPackets.mapIndexed { offset, packet ->
            ReceiveIdentity(envelope.sourceTimestampsMs[offset], MessageDigest.getInstance("SHA-256").digest(packet))
        }
        identities.forEachIndexed { offset, candidate ->
            val seq = envelope.firstSequence + offset
            val old = b.identities[seq]
            if (old != null && (old.timestamp != candidate.timestamp || !old.digest.contentEquals(candidate.digest))) return IncomingIngestResult.Rejected
            if (b.identities.lowerEntry(seq)?.value?.timestamp?.let { it > candidate.timestamp } == true ||
                b.identities.higherEntry(seq)?.value?.timestamp?.let { it < candidate.timestamp } == true) return IncomingIngestResult.Rejected
        }
        identities.forEachIndexed { offset, identity ->
            val seq = envelope.firstSequence + offset
            if (seq < b.receivedNextSequence) return@forEachIndexed
            if (heldFrames >= capacityFrames) {
                b.active = true
                val cursor = listenCursor()
                onFailure(ReceiveFailure("intake_refused", b.incarnationId, b.burstId, seq, seq + 1, "capacity"))
                return IncomingIngestResult.Overflow(cursor, overflowCursor == cursor).also { overflowCursor = cursor }
            }
            val packet = envelope.opusPackets[offset].copyOf()
            DetailedTrace.emit(TraceEvent.Custody) { TraceFacts(alias = alias(b.incarnationId + "/" + b.burstId), first = seq, count = 1, bytes = packet.size.toLong(), reason = TraceReason.Accepted) }
            // One credit includes encoded bytes, maximum 20-ms PCM, metadata and transfer slot.
            heldFrames++; identityCount++
            val custody = ReceiveCustody(b.incarnationId, b.burstId, seq) { cause ->
                heldFrames--
                DetailedTrace.emit(if (cause == null) TraceEvent.Consumed else TraceEvent.Loss) { TraceFacts(alias = alias(b.incarnationId + "/" + b.burstId), first = seq, count = 1, reason = if (cause == null) TraceReason.Drained else TraceReason.Failed) }
                if (cause != null) onFailure(ReceiveFailure("custody_lost", b.incarnationId, b.burstId, seq, seq + 1, cause))
                onCapacity()
            }
            b.identities[seq] = identity
            b.events.addLast(IncomingQueued.Frame(IncomingAudioFrame(seq, packet, receivedAtMs, identity.timestamp, custody)))
            b.receivedNextSequence = seq + 1
            maxFrameCount = maxOf(maxFrameCount, heldFrames)
        }
        b.lastWebSocketAtMs = receivedAtMs
        return IncomingIngestResult.Accepted
    }
    fun hasCapacity(): Boolean = heldFrames < capacityFrames &&
        (waitingIdentityReservation == 0L || (bursts.size < capacityFrames && reservedIdentities + waitingIdentityReservation <= identityCapacity))
    fun released(burstId: String) = Unit
    fun gaps(burstId: String, ranges: List<AudioSequenceRange>) {
        val b = current(burstId) ?: return
        var next = b.receivedNextSequence
        ranges.forEach { require(it.firstSequence <= next && it.nextSequence <= b.policy.maxFrames); next = maxOf(next, it.nextSequence) }
        ranges.forEach { range ->
            val first = maxOf(range.firstSequence, b.receivedNextSequence)
            if (range.nextSequence > first) {
                val previous = b.events.lastOrNull() as? IncomingQueued.Gap
                if (previous?.nextSequence == first) {
                    b.events.removeLast(); b.events.addLast(IncomingQueued.Gap(previous.firstSequence, range.nextSequence - previous.firstSequence))
                } else b.events.addLast(IncomingQueued.Gap(first, range.nextSequence - first))
                b.receivedNextSequence = range.nextSequence
            }
        }
    }
    fun sealed(burstId: String, finalNextSequence: Long?, resolvedNextSequence: Long) {
        val b = current(burstId) ?: return
        val reservedBefore = identityReservation(b)
        require(resolvedNextSequence == b.receivedNextSequence && resolvedNextSequence <= b.policy.maxFrames)
        require(finalNextSequence == null || finalNextSequence == resolvedNextSequence)
        b.finalNextSequence = finalNextSequence; b.resolvedNextSequence = resolvedNextSequence; b.sealed = true
        // A resolved prefix cannot admit new identities. Keep its actual replay
        // ledger, releasing only the unused worst-case reservation.
        reservedIdentities -= reservedBefore - identityReservation(b)
        nextCursorIndex = maxOf(nextCursorIndex, b.burstIndex + 1)
        onCapacity()
    }
    fun reset(cursor: ListenCursor) {
        DetailedTrace.emit(TraceEvent.Reset) { TraceFacts(first = cursor.burstIndex, next = cursor.nextSequence) }
        overflowCursor = null
        bursts.filter { it.incarnationId == incarnationId && it.burstIndex < cursor.burstIndex }.forEach(::closePrefix)
        val b = bursts.firstOrNull { it.incarnationId == incarnationId && it.burstIndex == cursor.burstIndex }
        if (b == null) pendingCursor = cursor else if (cursor.nextSequence > b.receivedNextSequence) {
            gaps(b.burstId, listOf(AudioSequenceRange(b.receivedNextSequence, cursor.nextSequence - b.receivedNextSequence)))
        }
        nextCursorIndex = maxOf(nextCursorIndex, cursor.burstIndex)
    }
    fun listenCursor(): ListenCursor {
        val b = bursts.firstOrNull { it.incarnationId == incarnationId && !it.sealed && it.burstIndex >= nextCursorIndex }
        return b?.let { ListenCursor(it.burstIndex, it.receivedNextSequence) } ?: pendingCursor ?: ListenCursor(nextCursorIndex, 0)
    }
    fun burstIndex(burstId: String): Long? = current(burstId)?.burstIndex
    fun poll(playbackQueueEmpty: Boolean = true): IncomingPoll {
        val b = bursts.firstOrNull() ?: return IncomingPoll.Empty
        if (b.sealed && b.events.isEmpty()) return if (playbackQueueEmpty)
            IncomingPoll.BurstEnded(b.burstId, b.burstIndex, b.incarnationId) else IncomingPoll.Waiting
        val startupFrames = minOf(b.policy.maxFrames, (RECEIVE_BUFFER_TARGET_MS / AudioConstants.FRAME_DURATION_MS).toLong())
        if (!b.active && !b.sealed && b.events.sumOf { it.nextSequence - it.firstSequence } < startupFrames) return IncomingPoll.Waiting
        return when (val event = b.events.firstOrNull()) {
            is IncomingQueued.Frame -> with(event.value) { IncomingPoll.Frame(b.burstId, b.burstIndex, sequence, packet, receivedAtMs, b.lastWebSocketAtMs, b.incarnationId, custody) }
            is IncomingQueued.Gap -> IncomingPoll.Loss(b.burstId, b.burstIndex, event.firstSequence, event.count.coerceAtMost(Int.MAX_VALUE.toLong()).toInt(), b.incarnationId)
            null -> IncomingPoll.Waiting
        }
    }
    // Transfer to an admitted playback queue. Its token remains charged until consumption/loss.
    fun commit(item: IncomingPoll): Boolean {
        val b = bursts.firstOrNull() ?: return false
        when (item) {
            is IncomingPoll.Frame -> {
                val event = b.events.firstOrNull() as? IncomingQueued.Frame ?: return false
                if (event.value.custody !== item.custody) return false
                b.events.removeFirst(); b.playbackSequence = item.sequence + 1; b.active = true
                DetailedTrace.emit(TraceEvent.Custody) { TraceFacts(alias = alias(item.incarnationId + "/" + item.burstId), first = item.sequence, reason = TraceReason.Enqueued) }
            }
            is IncomingPoll.Loss -> {
                val event = b.events.firstOrNull() as? IncomingQueued.Gap ?: return false
                if (item.incarnationId != b.incarnationId || item.burstId != b.burstId || item.firstSequence != event.firstSequence) return false
                b.events.removeFirst()
                if (item.count < event.count) b.events.addFirst(IncomingQueued.Gap(event.firstSequence + item.count, event.count - item.count))
                b.playbackSequence += item.count; b.active = true
            }
            is IncomingPoll.BurstEnded -> {
                if (!b.sealed || b.events.isNotEmpty() || item.incarnationId != b.incarnationId || item.burstId != b.burstId) return false
                bursts.removeFirst(); burstsById.remove(b.incarnationId to b.burstId)
                identityCount -= b.identities.size
                reservedIdentities -= identityReservation(b)
                onCapacity()
            }
            else -> return false
        }
        return true
    }
    fun isEmpty(): Boolean = bursts.isEmpty()
    fun frameCount(): Int = heldFrames
    fun accountedBytes(): Int = heldFrames * (AudioFrameCodec.MAX_OPUS_PACKET_BYTES + AudioConstants.PLAYBACK_PCM_BYTES_PER_FRAME + AUDIO_FRAME_ACCOUNTING_BYTES) + (reservedIdentities * 128).toInt()
    fun configure(value: AudioPolicy) { policy = value }
    private fun closePrefix(b: IncomingBurst) {
        if (b.sealed) return
        val reservedBefore = identityReservation(b)
        b.sealed = true; b.resolvedNextSequence = b.receivedNextSequence
        reservedIdentities -= reservedBefore - identityReservation(b)
        onCapacity()
        // Unknown tail stays unknown; no synthetic silence or clearing of held packets.
    }
    fun closeProtocol() { bursts.forEach(::closePrefix); pendingCursor = null; overflowCursor = null }
    fun sealedPlaybackPrefix(): String? = bursts.firstOrNull()?.takeIf { it.sealed && it.events.isEmpty() }
        ?.let { it.incarnationId + "/" + it.burstId }
    fun clear() { closeProtocol(); incarnationId = null; eligibleFromIndex = 0; nextCursorIndex = 0 }
}
