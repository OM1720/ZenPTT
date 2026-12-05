// Tracks one outstanding v5 ping per transport and derives clock samples from matching pongs.
package app.zenptt

internal data class ClockSample(val id: Int, val c1: Long, val s2: Long, val s3: Long, val c4: Long) {
    val rtt: Long get() = (c4 - c1) - (s3 - s2)

    fun mapping(policy: AudioPolicy): Pair<Long, Long> {
        val safe = AudioFrameCodec.MAX_SAFE_INTEGER
        require(listOf(c1, s2, s3, c4).all { it in 0..safe })
        require(c4 >= c1 && s3 >= s2)
        val duration = c4 - c1
        require(rtt >= 0 && duration < minOf(policy.audioLifetimeMs, policy.initialLeaseMs, policy.activeLeaseMs))
        val sum = (s2 - c1) + (s3 - c4)
        require(sum in -safe..safe)
        return Math.floorDiv(sum, 2L) to ((rtt + 1) / 2 + 1)
    }
}

internal enum class PongResult { Unmatched, Valid, InvalidSample, Late }

internal data class PongTimeout(val id: Int, val sent: Long, val waitMs: Long, val late: Boolean)

internal class HeartbeatState {
    private var outstanding: Pair<Int, Long>? = null
    private var lastSendMs: Long? = null
    private var lastNowMs: Long? = null
    private var nextId = 0
    private val samples = ArrayDeque<ClockSample>()
    val pendingCount: Int get() = if (outstanding == null) 0 else 1
    val latestSample: ClockSample? get() = samples.lastOrNull()
    var timeout: PongTimeout? = null
        private set

    fun checkTime(now: Long) {
        require(now in 0..AudioFrameCodec.MAX_SAFE_INTEGER && (lastNowMs == null || now >= lastNowMs!!))
        lastNowMs = now
    }
    fun expired(now: Long, policy: AudioPolicy, late: Boolean = false): Boolean {
        checkTime(now)
        val (id, sent) = outstanding ?: return false
        if (now - sent <= policy.pongTimeoutMs) return false
        if (timeout == null) timeout = PongTimeout(id, sent, now - sent, late)
        return true
    }
    fun delayUntilCheck(now: Long, policy: AudioPolicy): Long {
        checkTime(now)
        val due = outstanding?.let { it.second + policy.pongTimeoutMs + 1 }
            ?: lastSendMs?.let { it + policy.pingIntervalMs } ?: now
        return (due - now).coerceAtLeast(1)
    }
    fun nextPing(now: Long, policy: AudioPolicy): Pair<Int, Long>? {
        checkTime(now)
        if (outstanding != null || lastSendMs?.let { now - it < policy.pingIntervalMs } == true) return null
        check(nextId < Int.MAX_VALUE)
        return (nextId++ to now).also {
            outstanding = it; lastSendMs = now
            DetailedTrace.emit(TraceEvent.Heartbeat) { TraceFacts(operation = it.first.toLong(), time = now, deadline = now + policy.pongTimeoutMs, reason = TraceReason.Start) }
        }
    }
    fun pong(event: ControlEvent.Pong, now: Long, policy: AudioPolicy): PongResult {
        checkTime(now)
        if (outstanding != (event.id to event.clientSendMs)) return PongResult.Unmatched
        if (expired(now, policy, late = true)) return PongResult.Late
        val sample = ClockSample(event.id, event.clientSendMs, event.serverReceiveMs, event.serverSendMs, now)
        outstanding = null
        val mapping = try {
            sample.mapping(policy)
        } catch (_: IllegalArgumentException) {
            return PongResult.InvalidSample
        }
        DetailedTrace.emit(TraceEvent.Clock) { TraceFacts(operation = event.id.toLong(), time = now, offset = mapping.first, count = mapping.second) }
        samples.addLast(sample)
        if (samples.size > 2) samples.removeFirst()
        return PongResult.Valid
    }
}
