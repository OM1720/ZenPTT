// Maintains only functional link and audio-quality metrics used by the UI.
package app.zenptt

import android.os.SystemClock

class Diagnostics(private val nowMs: () -> Long = SystemClock::elapsedRealtime) {
    internal fun monotonicNowMs(): Long = nowMs()
    private var pttPressedAt: Long? = null
    private var pttRequestedAt: Long? = null
    private var pttGrantedAt: Long? = null
    private var lastSequence: Long? = null
    private var lastBurstIndex: Long? = null
    private var outgoingBacklogActive = false
    var lastRttMs: Long? = null
        private set
    var lastPttGrantMs: Long? = null
        private set
    var sequenceGaps = 0L
        private set
    var recentSequenceGaps: Long? = null
        private set
    var lastCaptureStartMs: Long? = null
        private set
    var lastFirstAudioMs: Long? = null
        private set
    var maxOutgoingQueueBytes = 0L
        private set
    var outgoingBacklogEvents = 0L
        private set
    var lastPttDenial: String? = null
        private set

    @Synchronized
    fun pttPressed(press: PttPressResult) {
        if (press.requestCreated) {
            pttPressedAt = nowMs()
            lastCaptureStartMs = null
            lastFirstAudioMs = null
        }

    }

    @Synchronized
    fun captureStarted() {
        pttPressedAt?.let { lastCaptureStartMs = nowMs() - it }
        pttPressedAt = null
    }

    @Synchronized
    fun pongReceived(sentAtMs: Long) {
        val now = nowMs()
        lastRttMs = (now - sentAtMs).coerceAtLeast(0)
    }

    @Synchronized
    fun pttRequested() {
        pttRequestedAt = nowMs()
    }

    @Synchronized
    fun pttGranted() {
        pttRequestedAt?.let { lastPttGrantMs = nowMs() - it }
        lastPttDenial = null
        pttRequestedAt = null
        pttGrantedAt = nowMs()
    }

    @Synchronized
    fun audioSent() {
        val grantedAt = pttGrantedAt ?: return
        lastFirstAudioMs = nowMs() - grantedAt
        pttGrantedAt = null
    }

    @Synchronized
    fun pttDenied(reason: String) {
        pttRequestedAt = null
        pttGrantedAt = null
        lastPttDenial = reason
    }

    @Synchronized
    fun outgoingAudioQueue(queueBytes: Long, limitExceeded: Boolean) {
        maxOutgoingQueueBytes = maxOf(maxOutgoingQueueBytes, queueBytes)
        if (limitExceeded && !outgoingBacklogActive) {
            outgoingBacklogEvents++
        }
        outgoingBacklogActive = limitExceeded
    }

    @Synchronized
    fun audioFrame(burstIndex: Long, sequence: Long) {
        selectPlaybackBurst(burstIndex)
        val expected = lastSequence?.plus(1)
        if (expected != null && sequence > expected) addSequenceGaps(sequence - expected)
        lastSequence = sequence
    }

    @Synchronized
    fun audioLoss(burstIndex: Long, firstSequence: Long, count: Int) {
        if (count <= 0) return
        selectPlaybackBurst(burstIndex)
        addSequenceGaps(count.toLong())
        lastSequence = firstSequence + count - 1
    }

    @Synchronized
    private fun selectPlaybackBurst(burstIndex: Long) {
        if (lastBurstIndex == burstIndex) return
        lastBurstIndex = burstIndex
        lastSequence = null
        recentSequenceGaps = 0
    }

    @Synchronized
    private fun addSequenceGaps(count: Long) {
        sequenceGaps += count
        recentSequenceGaps = (recentSequenceGaps ?: 0) + count
    }

    @Synchronized
    fun resetLinkMetrics() {
        lastRttMs = null
        lastPttGrantMs = null
        lastBurstIndex = null
        lastSequence = null
        recentSequenceGaps = null
    }

    @Synchronized
    fun linkMetrics(): LinkMetrics = LinkMetrics(
        rttMs = lastRttMs,
        pttGrantMs = lastPttGrantMs,
        recentSequenceGaps = recentSequenceGaps,
    )

    @Synchronized
    fun summary(): String =
        "RTT ${lastRttMs?.let { "${it}ms" } ?: "—"} · " +
            "PTT ${lastPttGrantMs?.let { "${it}ms" } ?: "—"} · Gaps $sequenceGaps"

    @Synchronized
    fun reliabilitySummary(): String =
        summary() +
            " | Capture ${lastCaptureStartMs?.let { "${it}ms" } ?: "-"}" +
            " | First ${lastFirstAudioMs?.let { "${it}ms" } ?: "-"}" +
            " | Queue ${maxOutgoingQueueBytes}B/${outgoingBacklogEvents}" +
            " | Denial ${lastPttDenial ?: "-"}"
}
