// Consumes bounded Opus/loss/end events into AudioTrack and completes callbacks after drain.
// Keeps decoder state within a burst and fences queued work by playback generation.
package app.zenptt

import android.media.AudioFormat
import android.media.AudioTrack
import android.os.SystemClock
import android.util.Log
import kotlinx.coroutines.delay
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.withContext
import kotlinx.coroutines.selects.select
import kotlinx.coroutines.selects.onTimeout
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference
import kotlinx.coroutines.channels.Channel

// Poll expiry must not cancel a receive that already removed a charged event.
// The bounded handoff records cleanup ownership before observing external stop.
@OptIn(kotlinx.coroutines.ExperimentalCoroutinesApi::class)
internal suspend fun <T : Any> takePlaybackEvent(queue: kotlinx.coroutines.channels.ReceiveChannel<T>,
                                              own: (T) -> Unit): T? {
    val event = withContext(NonCancellable) {
        select<T?> {
            queue.onReceive { value -> own(value); value }
            onTimeout(10) { null }
        }
    }
    currentCoroutineContext().ensureActive()
    return event
}

private sealed interface PlaybackEvent {
    data class Frame(val generation: Long, val burstId: String, val message: ByteArray, val consumed: () -> Unit, val lost: (String) -> Unit) : PlaybackEvent
    data class Loss(val generation: Long, val burstId: String, val frameCount: Int) : PlaybackEvent
    data class End(val generation: Long, val onPlaybackDrained: () -> Unit, val onPlaybackFailed: () -> Unit) : PlaybackEvent
}

private const val PCM_BYTES_PER_SAMPLE = 2L
private const val PLAYBACK_WRITE_AHEAD_MS = 100L
private const val MILLIS_PER_SECOND = 1_000L
private const val PLAYBACK_WRITE_AHEAD_FRAMES =
    AudioConstants.PLAYBACK_SAMPLE_RATE * PLAYBACK_WRITE_AHEAD_MS / MILLIS_PER_SECOND

internal sealed interface PlaybackObservation {
    data class DecoderReset(val burstId: String, val incarnationId: String? = null) : PlaybackObservation
    data class Pcm(val burstId: String, val bytes: ByteArray, val incarnationId: String? = null) : PlaybackObservation
}

internal data class AudioPlaybackSnapshot(
    val queuedFrames: Int,
    val maxQueuedFrames: Int,
    val generation: Long,
    val starts: Int,
    val stops: Int,
    val stopReason: String,
    val maxWriteAheadMs: Long,
)

internal class PlaybackUnderrunDiagnostics(private val maxEvents: Int = 10) {
    var observedCount: Int = 0
        private set
    var recordedEvents: Int = 0
        private set

    fun observe(
        currentCount: Int,
        framesWritten: Long,
        playbackHeadFrames: Long,
        queuedFrames: Int,
        queueWaitMs: Long,
        writeGapMs: Long,
    ): String? {
        if (currentCount <= observedCount) return null
        val delta = currentCount - observedCount
        observedCount = currentCount
        if (recordedEvents >= maxEvents) return null
        recordedEvents++
        val aheadFrames = (framesWritten - playbackHeadFrames).coerceAtLeast(0)
        val aheadMs = aheadFrames * MILLIS_PER_SECOND / AudioConstants.PLAYBACK_SAMPLE_RATE
        return "playback underrun count=$currentCount delta=$delta " +
            "written=$framesWritten head=$playbackHeadFrames ahead=${aheadMs}ms " +
            "queued=$queuedFrames queue_wait=${queueWaitMs.coerceAtLeast(0)}ms " +
            "write_gap=${writeGapMs.coerceAtLeast(0)}ms"
    }
}

internal class PlaybackStreamDecoder(
    private val decoder: OpusDecoder = OpusDecoder(),
    private val onReset: (String) -> Unit = {},
) : AutoCloseable {
    private var currentBurstId: String? = null

    fun decode(burstId: String, message: ByteArray): List<ByteArray> {
        enter(burstId)
        return decoder.decode(message)
    }

    fun decodeLoss(burstId: String, frameCount: Int): List<ByteArray> {
        enter(burstId)
        return decoder.decodeLoss(frameCount)
    }

    fun resetForLongLoss(burstId: String) {
        if (!enter(burstId)) reset(burstId)
    }

    private fun enter(burstId: String): Boolean {
        val changed = currentBurstId != null && currentBurstId != burstId
        if (changed) reset(burstId)
        currentBurstId = burstId
        return changed
    }

    private fun reset(burstId: String) {
        decoder.reset()
        onReset(burstId)
    }

    override fun close() = decoder.close()
}

internal class PlaybackRouteUnavailable : IllegalStateException("Playback route is unavailable")

internal class AudioPlayback(
    maxBufferedFrames: Int,
    private val routeController: AudioRouteController,
    private val diagnostic: (String, Map<String, Any>) -> Unit,
    private val observe: (PlaybackObservation) -> Unit,
    private val awaitPlaybackWake: suspend () -> Unit,
    private val observeLifecycle: (AudioLifecycleObservation) -> Unit = {},
) {
    private fun recordDiagnostic(message: String) = diagnostic(message, emptyMap())

    private val queue = Channel<PlaybackEvent>(capacity = maxBufferedFrames + 1)
    private val queueState = PlaybackQueueState(maxBufferedFrames)
    private val incomingTransmissionActive = AtomicBoolean(false)
    private val metricsGeneration = AtomicLong()
    private val transmissionStartedAt = AtomicLong()
    private val firstFrameDelayMs = AtomicLong(METRIC_NOT_RECORDED)
    private val trackStartDelayMs = AtomicLong(METRIC_NOT_RECORDED)
    private val firstPcmDelayMs = AtomicLong(METRIC_NOT_RECORDED)
    private val trackStarts = AtomicInteger()
    private val trackStops = AtomicInteger()
    private val stopReason = AtomicReference("none")
    private val maxWriteAheadFrames = AtomicLong()
    private val activeTrack = AtomicReference<AudioTrack?>()
    private val activeFramesWritten = AtomicLong()
    private val activePlaybackHead = AtomicLong()
    private val sealedPrefix = AtomicReference<String?>()

    fun drainPrefix(burstId: String) { sealedPrefix.set(burstId) }

    fun transmissionStarted() {
        sealedPrefix.set(null)
        incomingTransmissionActive.set(true)
        val generation = queueState.transmissionStarted()
        metricsGeneration.set(generation)
        transmissionStartedAt.set(SystemClock.elapsedRealtime())
        firstFrameDelayMs.set(METRIC_NOT_RECORDED)
        trackStartDelayMs.set(METRIC_NOT_RECORDED)
        firstPcmDelayMs.set(METRIC_NOT_RECORDED)
        trackStarts.set(0)
        trackStops.set(0)
        stopReason.set("active")
        maxWriteAheadFrames.set(0)
    }

    fun transmissionEnded(
        playbackActive: Boolean,
        onPlaybackDrained: () -> Unit,
        onPlaybackFailed: () -> Unit,
    ): (() -> Unit)? {
        val generation = queueState.transmissionEnded()
        try {
            return if (generation != null && (queueState.hasQueuedFrames() || playbackActive)) {
                check(queue.trySend(PlaybackEvent.End(generation, onPlaybackDrained, onPlaybackFailed)).isSuccess) {
                    "Reserved playback end slot is unavailable"
                }
                null
            } else {
                if (generation != null && queueState.failed(generation)) onPlaybackFailed else onPlaybackDrained
            }
        } finally {
            // A timed-out reader can retire only after the end marker is published.
            incomingTransmissionActive.set(false)
        }
    }

    fun enqueue(burstId: String, message: ByteArray, consumed: () -> Unit = {}, lost: (String) -> Unit = {}): Boolean {
        val generation = queueState.reserveFrame()
        if (generation == null) {
            if (queueState.snapshot().queuedFrames >= queueState.snapshot().maxQueuedFrames) {
                recordDiagnostic("playback hard_limit frames=${queueState.snapshot().maxQueuedFrames}")
            }
            return false
        }
        if (queue.trySend(PlaybackEvent.Frame(generation, burstId, message, consumed, lost)).isFailure) {
            queueState.frameConsumed(generation)
            return false
        }
        recordDelay(firstFrameDelayMs, generation)
        return true
    }

    fun enqueueLoss(burstId: String, frameCount: Int): Boolean {
        if (frameCount <= 0) return false
        val generation = queueState.reserveFrame() ?: return false
        if (queue.trySend(PlaybackEvent.Loss(generation, burstId, frameCount)).isFailure) {
            queueState.frameConsumed(generation)
            return false
        }
        return true
    }

    fun stop(cause: String = "explicit_discard"): List<() -> Unit> {
        incomingTransmissionActive.set(false)
        queueState.transmissionFailed()
        val callbacks = mutableListOf<() -> Unit>()
        while (true) {
            when (val event = queue.tryReceive().getOrNull() ?: break) {
                is PlaybackEvent.Frame -> { queueState.frameConsumed(event.generation); event.lost(cause) }
                is PlaybackEvent.Loss -> queueState.frameConsumed(event.generation)
                is PlaybackEvent.End -> callbacks += event.onPlaybackFailed
            }
        }
        return callbacks
    }

    fun hasQueuedFrames(): Boolean = queueState.hasQueuedFrames()

    @OptIn(kotlinx.coroutines.ExperimentalCoroutinesApi::class)
    fun hasQueuedEvents(): Boolean = !queue.isEmpty

    fun backlogEmpty(): Boolean {
        if (queueState.hasQueuedFrames()) return false
        if (activeTrack.get() == null) return true
        val written = activeFramesWritten.get()
        return activePlaybackHead.get() >= written
    }

    fun snapshot(): AudioPlaybackSnapshot {
        val queueSnapshot = queueState.snapshot()
        return AudioPlaybackSnapshot(
            queuedFrames = queueSnapshot.queuedFrames,
            maxQueuedFrames = queueSnapshot.maxQueuedFrames,
            generation = metricsGeneration.get(),
            starts = trackStarts.get(),
            stops = trackStops.get(),
            stopReason = stopReason.get(),
            maxWriteAheadMs = maxWriteAheadFrames.get() * MILLIS_PER_SECOND /
                AudioConstants.PLAYBACK_SAMPLE_RATE,
        )
    }

    fun debugReportFields(): List<String> {
        val snapshot = queueState.snapshot()
        return listOf(
            "audio.playback_queue=${snapshot.queuedFrames}/${snapshot.maxQueuedFrames}",
            "audio.playback_latency=" +
                "first_frame=${metricValue(firstFrameDelayMs)}," +
                "track_start=${metricValue(trackStartDelayMs)}," +
                "first_pcm=${metricValue(firstPcmDelayMs)}",
            "audio.playback_lifecycle=" +
                "generation=${metricsGeneration.get()}," +
                "starts=${trackStarts.get()}," +
                "stops=${trackStops.get()}," +
                "last_reason=${stopReason.get()}",
            "audio.playback_write_ahead=" +
                "max=${maxWriteAheadFrames.get() * MILLIS_PER_SECOND / AudioConstants.PLAYBACK_SAMPLE_RATE}ms," +
                "limit=${PLAYBACK_WRITE_AHEAD_MS}ms",
        )
    }

    fun completeImmediately(callback: () -> Unit) {
        completeCallback(callback)
    }

    suspend fun run() {
        var track: AudioTrack? = null
        var generation: Long? = null
        var currentStopReason = "timeout"
        var trackStartedAt = 0L
        var framesWritten = 0L
        var lastWriteAtMs = 0L
        var onPlaybackDrained: (() -> Unit)? = null
        var onPlaybackFailed: (() -> Unit)? = null
        val callbacksAfterRelease = mutableListOf<() -> Unit>()
        val playbackDrainCompletion = PlaybackDrainCompletion()
        val consumption = PlaybackConsumptionLedger()
        fun readPlaybackHead(): Long {
            // An unstarted track has no submitted frames and cannot grant consumption credits.
            val currentTrack = track ?: return 0L
            if (trackStartedAt == 0L) return 0L
            return consumption.observePlaybackHead(
                currentTrack.playbackHeadPosition, framesWritten, currentTrack.playState == AudioTrack.PLAYSTATE_PLAYING,
                observedAtMs = SystemClock.uptimeMillis(),
            ).also(activePlaybackHead::set)
        }
        var decodingFrame: PlaybackEvent.Frame? = null
        var decoderKey: String? = null
        var decodingLossGeneration: Long? = null
        val underrunDiagnostics = PlaybackUnderrunDiagnostics()
        try {
            PlaybackStreamDecoder(
                onReset = { burstId ->
                    DetailedTrace.emit(TraceEvent.Decode) { TraceFacts(alias = alias(burstId), reason = TraceReason.Start) }
                    recordDiagnostic("playback decoder reset burst=$burstId")
                    observe(PlaybackObservation.DecoderReset(burstId.substringAfterLast('/'), burstId.substringBefore('/').takeIf { '/' in burstId }))
                },
            ).use { decoder ->
                suspend fun writePcm(
                    pcm: ByteArray,
                    eventGeneration: Long,
                    eventQueueWaitMs: Long,
                ) {
                    val currentTrack = checkNotNull(track)
                    var offset = 0
                    var queueWaitMs = eventQueueWaitMs
                    while (offset < pcm.size) {
                        val playbackHead = readPlaybackHead()
                        consumption.advance(playbackHead)
                        val requestedFrames = (pcm.size - offset) / PCM_BYTES_PER_SAMPLE
                        val writableFrames = playbackWritableFrames(
                            framesWritten = framesWritten,
                            playbackHeadFrames = playbackHead,
                            maximumAheadFrames = PLAYBACK_WRITE_AHEAD_FRAMES,
                            requestedFrames = requestedFrames,
                        )
                        if (writableFrames == 0L) {
                            delay(PLAYBACK_WRITE_AHEAD_POLL_MS)
                            continue
                        }
                        val writeStartedAtMs = SystemClock.elapsedRealtime()
                        val currentUnderruns = runCatching { currentTrack.underrunCount }
                            .getOrDefault(underrunDiagnostics.observedCount)
                        if (currentUnderruns > underrunDiagnostics.observedCount) {
                            val queued = queueState.snapshot().queuedFrames
                            val writeGapMs = (writeStartedAtMs - lastWriteAtMs).coerceAtLeast(0)
                            underrunDiagnostics.observe(
                                currentCount = currentUnderruns,
                                framesWritten = framesWritten,
                                playbackHeadFrames = playbackHead,
                                queuedFrames = queued,
                                queueWaitMs = queueWaitMs,
                                writeGapMs = writeGapMs,
                            )?.let { message ->
                                diagnostic(message, mapOf("count" to currentUnderruns, "queueFrames" to queued,
                                    "frames" to framesWritten / AudioConstants.PLAYBACK_SAMPLES_PER_FRAME,
                                    "durationMs" to writeGapMs))
                            }
                        }
                        val written = currentTrack.write(
                            pcm,
                            offset,
                            (writableFrames * PCM_BYTES_PER_SAMPLE).toInt(),
                            AudioTrack.WRITE_BLOCKING,
                        )
                        check(written > 0) { "AudioTrack write failed" }
                        lastWriteAtMs = SystemClock.elapsedRealtime()
                        queueWaitMs = 0
                        offset += written
                        framesWritten += written / PCM_BYTES_PER_SAMPLE
                        activeFramesWritten.set(framesWritten)
                        val headAfterWrite = readPlaybackHead()
                        DetailedTrace.emit(TraceEvent.Playback) { TraceFacts(generation = eventGeneration,
                            bytes = written.toLong(), next = framesWritten, count = headAfterWrite, reason = TraceReason.Written) }
                        val aheadAfterWrite = (framesWritten - headAfterWrite).coerceAtLeast(0)
                        maxWriteAheadFrames.accumulateAndGet(aheadAfterWrite) { current, candidate ->
                            maxOf(current, candidate)
                        }
                        recordDelay(firstPcmDelayMs, eventGeneration)
                    }
                }
                var consecutiveLoss = 0
                suspend fun finishGap() {
                    if (consecutiveLoss in 1..MAX_PLC_FRAMES) {
                        val key = checkNotNull(decoderKey)
                        for (pcm in decoder.decodeLoss(key, consecutiveLoss)) {
                            observe(PlaybackObservation.Pcm(key.substringAfterLast('/'), pcm, key.substringBefore('/').takeIf { '/' in key }))
                            writePcm(pcm, checkNotNull(generation), 0)
                        }
                    }
                    consecutiveLoss = 0
                }
                suspend fun enterConsumedBoundary(key: String) {
                    if (decoderKey != null && decoderKey != key) {
                        finishGap()
                        awaitPlaybackDrain(checkNotNull(track), framesWritten, underrunDiagnostics.observedCount, ::readPlaybackHead) { consumption.advance(it) }
                        check(readPlaybackHead() >= framesWritten) {
                            "Previous burst did not drain"
                        }
                    }
                    decoderKey = key
                }
                suspend fun startTrack() {
                    awaitPlaybackWake()
                    if (!routeController.prepare("playback")) throw PlaybackRouteUnavailable()
                    val minimum = AudioTrack.getMinBufferSize(
                        AudioConstants.PLAYBACK_SAMPLE_RATE,
                        AudioFormat.CHANNEL_OUT_MONO,
                        AudioFormat.ENCODING_PCM_16BIT,
                    )
                    val currentTrack = voiceAudioTrackBuilder()
                        .setBufferSizeInBytes(playbackBufferSizeBytes(minimum))
                        .build()
                    track = currentTrack
                    check(currentTrack.setPreferredDevice(routeController.preferredOutput())) { "Playback output is unavailable" }
                    val capacityFrames = currentTrack.bufferCapacityInFrames
                    check(capacityFrames > 0) { "Playback buffer capacity is unavailable" }
                    val requestedStartThresholdFrames = playbackStartThresholdFrames(capacityFrames, minimum)
                    val actualStartThresholdFrames = currentTrack.setStartThresholdInFrames(
                        requestedStartThresholdFrames,
                    )
                    check(actualStartThresholdFrames in requestedStartThresholdFrames..PLAYBACK_WRITE_AHEAD_FRAMES.toInt()) {
                        "Playback start threshold is unavailable: $actualStartThresholdFrames"
                    }
                    recordDiagnostic(
                        "playback prepared capacity=$capacityFrames buffer=${currentTrack.bufferSizeInFrames} " +
                            "requested_threshold=$requestedStartThresholdFrames " +
                            "threshold=$actualStartThresholdFrames " +
                            "write_ahead_limit=${PLAYBACK_WRITE_AHEAD_MS}ms",
                    )
                    currentTrack.play()
                    V5CaptureTrace.emit("playback_track") {
                        mapOf("sample_rate" to currentTrack.sampleRate, "playback_rate" to currentTrack.playbackRate,
                            "speed" to currentTrack.playbackParams.speed, "pitch" to currentTrack.playbackParams.pitch)
                    }
                    check(routeController.verifyOutput { currentTrack.routedDevice }) { "Playback output did not match" }
                    activeTrack.set(currentTrack)
                    activeFramesWritten.set(0)
                    activePlaybackHead.set(0)
                    trackStartedAt = SystemClock.elapsedRealtime()
                    lastWriteAtMs = trackStartedAt
                    recordDiagnostic(
                        "playback started routed=${routeController.deviceSummary(currentTrack.routedDevice)}",
                    )
                }
                while (true) {
                    val queueWaitStartedAtMs = SystemClock.elapsedRealtime()
                    val event = takePlaybackEvent(queue) { received ->
                        when (received) {
                            is PlaybackEvent.Frame -> decodingFrame = received
                            is PlaybackEvent.Loss -> decodingLossGeneration = received.generation
                            is PlaybackEvent.End -> onPlaybackFailed = received.onPlaybackFailed
                        }
                    }
                    consumption.advance(readPlaybackHead())
                    if (event == null) {
                        val prefix = sealedPrefix.get()
                        if (prefix != null && prefix == decoderKey) {
                            finishGap()
                            // A sealed short prefix cannot fill AudioTrack's normal start threshold.
                            // Keep its custody and the current generation until the device drains it.
                            awaitPlaybackDrain(checkNotNull(track), framesWritten, underrunDiagnostics.observedCount,
                                ::readPlaybackHead) { consumption.advance(it) }
                            sealedPrefix.compareAndSet(prefix, null)
                        }
                        if (incomingTransmissionActive.get() || queueState.hasQueuedFrames() || hasQueuedEvents()) continue
                        finishGap()
                        break
                    }
                    val queueWaitMs = SystemClock.elapsedRealtime() - queueWaitStartedAtMs
                    when (event) {
                        is PlaybackEvent.Frame -> {
                            if (generation == null) {
                                startTrack()
                                generation = event.generation
                                recordTrackStarted(event.generation, trackStartedAt)
                            }
                            check(generation == event.generation) { "Playback order changed" }
                            enterConsumedBoundary(event.burstId)
                            DetailedTrace.emit(TraceEvent.Decode) { TraceFacts(alias = alias(event.burstId), bytes = event.message.size.toLong()) }
                            finishGap()
                            val decoded = try {
                                decoder.decode(event.burstId, event.message)
                            } catch (_: InvalidOpusPacket) {
                                decodingFrame = null
                                queueState.frameConsumed(event.generation)
                                event.lost("decode_failure")
                                continue
                            }
                            var firstPcm = true
                            for (pcm in decoded) {
                                DetailedTrace.emit(TraceEvent.Decode) { TraceFacts(alias = alias(event.burstId), bytes = pcm.size.toLong(), reason = TraceReason.Accepted) }
                                observe(PlaybackObservation.Pcm(event.burstId.substringAfterLast('/'), pcm, event.burstId.substringBefore('/').takeIf { '/' in event.burstId }))
                                writePcm(pcm, event.generation, if (firstPcm) queueWaitMs else 0)
                                firstPcm = false
                            }
                            val consumedBoundary = framesWritten
                            DetailedTrace.emit(TraceEvent.Playback) { TraceFacts(alias = alias(event.burstId), next = consumedBoundary, reason = TraceReason.Written) }
                            V5CaptureTrace.emit("playback_packet_submitted") {
                                mapOf("burst_id" to event.burstId, "boundary" to consumedBoundary,
                                    "packet_sha256" to V5CaptureTrace.packetHash(event.message))
                            }
                            consumption.submitted(consumedBoundary, {
                                V5CaptureTrace.emit("device_consumed_callback") {
                                    mapOf("burst_id" to event.burstId, "boundary" to consumedBoundary,
                                        "head" to activePlaybackHead.get(),
                                        "raw_head" to (checkNotNull(track).playbackHeadPosition.toLong() and PLAYBACK_HEAD_MASK),
                                        "packet_sha256" to V5CaptureTrace.packetHash(event.message))
                                }
                                DetailedTrace.emit(TraceEvent.Consumed) { TraceFacts(alias = alias(event.burstId), next = consumedBoundary) }
                                queueState.frameConsumed(event.generation); event.consumed()
                            }, { cause -> queueState.frameConsumed(event.generation); event.lost(cause) })
                            decodingFrame = null
                            consumption.advance(readPlaybackHead())
                        }
                        is PlaybackEvent.Loss -> {
                            if (generation == null) {
                                startTrack()
                                generation = event.generation
                                recordTrackStarted(event.generation, trackStartedAt)
                            }
                            if (generation != event.generation) {
                                queueState.frameConsumed(event.generation)
                                decodingLossGeneration = null
                                continue
                            }
                            enterConsumedBoundary(event.burstId)
                            val previousLoss = consecutiveLoss
                            consecutiveLoss += event.frameCount.coerceAtMost(MAX_PLC_FRAMES + 1 - consecutiveLoss)
                            if (previousLoss <= MAX_PLC_FRAMES && consecutiveLoss > MAX_PLC_FRAMES) {
                                awaitPlaybackDrain(checkNotNull(track), framesWritten, underrunDiagnostics.observedCount, ::readPlaybackHead) { consumption.advance(it) }
                                check(readPlaybackHead() >= framesWritten)
                                decoder.resetForLongLoss(event.burstId)
                                val pcm = staticGapPcm()
                                observe(PlaybackObservation.Pcm(event.burstId.substringAfterLast('/'), pcm, event.burstId.substringBefore('/').takeIf { '/' in event.burstId }))
                                writePcm(pcm, event.generation, queueWaitMs)
                            }
                            recordDiagnostic("playback loss frames=${event.frameCount}")
                            queueState.frameConsumed(event.generation)
                            decodingLossGeneration = null
                        }
                        is PlaybackEvent.End -> {
                            if (generation == null || generation == event.generation) {
                                finishGap()
                                currentStopReason = "end"
                                if (!queueState.failed(event.generation)) onPlaybackDrained = event.onPlaybackDrained
                                onPlaybackFailed = event.onPlaybackFailed
                                break
                            } else {
                                callbacksAfterRelease += event.onPlaybackDrained
                                onPlaybackFailed = null
                            }
                        }
                    }
                }
            }

            if (onPlaybackDrained != null) {
                playbackDrainCompletion.await {
                    val currentTrack = track
                    if (currentTrack == null) {
                        check(framesWritten == 0L) { "Uncreated track has submitted frames" }
                    } else {
                        awaitPlaybackDrain(currentTrack, framesWritten, underrunDiagnostics.observedCount, ::readPlaybackHead) {
                            consumption.advance(it)
                        }
                    }
                }
            }
        } finally {
            consumption.advance(runCatching { readPlaybackHead() }.getOrDefault(0))
            consumption.fail("rendering_failure")
            decodingLossGeneration?.let(queueState::frameConsumed)
            decodingFrame?.let { queueState.frameConsumed(it.generation); it.lost("decode_or_render_failure") }
            val underruns = track?.let { currentTrack ->
                activeTrack.compareAndSet(currentTrack, null)
                activeFramesWritten.set(0)
                activePlaybackHead.set(0)
                val count = runCatching { currentTrack.underrunCount }.getOrDefault(-1)
                runCatching { currentTrack.stop() }
                currentTrack.release()
                observeLifecycle(AudioLifecycleObservation.PlaybackReleased)
                count
            } ?: -1
            val queued = queueState.snapshot().queuedFrames
            generation?.let { recordStopped(it, currentStopReason) }
            diagnostic(
                "playback stopped generation=${generation ?: "none"} " +
                    "reason=$currentStopReason queued=$queued underruns=$underruns",
                if (underruns >= 0) mapOf("state" to "ending", "count" to underruns,
                    "frames" to framesWritten / AudioConstants.PLAYBACK_SAMPLES_PER_FRAME) else emptyMap(),
            )
            callbacksAfterRelease.forEach(::completeCallback)
            onPlaybackDrained?.let { callback ->
                playbackDrainCompletion.completeAfterRelease {
                    completeCallback(callback)
                }
            }
            onPlaybackFailed?.let { callback ->
                playbackDrainCompletion.failAfterRelease { completeCallback(callback) }
            }
        }
    }

    private suspend fun awaitPlaybackDrain(
        track: AudioTrack,
        framesWritten: Long,
        observedUnderruns: Int,
        headPosition: () -> Long,
        onHead: (Long) -> Unit,
    ) {
        val underrunsBefore = runCatching { track.underrunCount }.getOrDefault(observedUnderruns)
        val startupThreshold = track.startThresholdInFrames
        val pendingFrames = (framesWritten - headPosition().also(onHead)).coerceAtLeast(0)
        val shortDrain = pendingFrames in 1L until startupThreshold.toLong()
        if (shortDrain) {
            // An ended short burst cannot fill the normal startup buffer.
            check(track.setStartThresholdInFrames(pendingFrames.toInt()) == pendingFrames.toInt())
        }
        val result = waitForPlaybackDrain(
            framesWritten = framesWritten,
            sampleRate = AudioConstants.PLAYBACK_SAMPLE_RATE,
            playbackHeadFrames = {
                headPosition().also(onHead)
            },
            nowMs = SystemClock::elapsedRealtime,
            wait = { delayMs -> delay(delayMs) },
        )
        DetailedTrace.emit(TraceEvent.Playback) { TraceFacts(next = result.headFrames, count = framesWritten, accepted = result.completed, reason = TraceReason.Drained) }
        if (!result.completed) recordDiagnostic("playback custody_lost cause=drain_timeout")
        val underrunsAfter = runCatching { track.underrunCount }.getOrDefault(underrunsBefore)
        V5CaptureTrace.emit("playback_drain_head") {
            mapOf("frames_written" to framesWritten, "head" to result.headFrames, "completed" to result.completed,
                "sample_rate" to track.sampleRate, "playback_rate" to track.playbackRate,
                "speed" to track.playbackParams.speed, "pitch" to track.playbackParams.pitch)
        }
        recordDiagnostic(
            "playback drain frames=$framesWritten head=${result.headFrames} " +
                "completed=${result.completed} elapsed=${result.elapsedMs}ms " +
                "underruns_observed=$observedUnderruns " +
                "underruns_before=$underrunsBefore underruns_after=$underrunsAfter",
        )
        check(result.completed) { "Playback drain did not complete" }
        if (shortDrain) {
            check(track.setStartThresholdInFrames(startupThreshold) == startupThreshold)
        }
    }

    private fun recordTrackStarted(generation: Long, startedAt: Long) {
        if (metricsGeneration.get() != generation) return
        trackStarts.incrementAndGet()
        recordDelay(trackStartDelayMs, generation, startedAt)
    }

    private fun recordStopped(generation: Long, reason: String) {
        if (metricsGeneration.get() != generation) return
        trackStops.incrementAndGet()
        stopReason.set(reason)
    }

    private fun recordDelay(
        target: AtomicLong,
        generation: Long,
        now: Long = SystemClock.elapsedRealtime(),
    ) {
        if (metricsGeneration.get() != generation) return
        val startedAt = transmissionStartedAt.get()
        if (startedAt <= 0) return
        target.compareAndSet(METRIC_NOT_RECORDED, (now - startedAt).coerceAtLeast(0))
    }

    private fun metricValue(metric: AtomicLong): String =
        metric.get().takeIf { it >= 0 }?.let { "${it}ms" } ?: "not_recorded"

    private fun completeCallback(callback: () -> Unit) {
        runCatching(callback).onFailure { Log.e(TAG, "playback_drained_callback_failed", it) }
    }

    private fun staticGapPcm(): ByteArray {
        val pcm = ByteArray(AudioConstants.PLAYBACK_PCM_BYTES_PER_FRAME * STATIC_GAP_FRAMES)
        var state = 0x13579BDF
        var offset = 0
        while (offset < pcm.size) {
            state = state * 1103515245 + 12345
            val sample = (((state ushr 16) and 0x7fff) % 1200 - 600).toShort()
            pcm[offset] = (sample.toInt() and 0xff).toByte()
            pcm[offset + 1] = ((sample.toInt() ushr 8) and 0xff).toByte()
            offset += 2
        }
        return pcm
    }

    private companion object {
        const val TAG = "ZenPTT.Audio"
        const val PLAYBACK_IDLE_TIMEOUT_MS = 300L
        const val PLAYBACK_TIMEOUT_GRACE_MS = 500L
        const val METRIC_NOT_RECORDED = -1L
        const val MAX_PLC_FRAMES = 3
        const val STATIC_GAP_FRAMES = 4
        const val PLAYBACK_WRITE_AHEAD_POLL_MS = 5L
    }
}

internal fun playbackBufferSizeBytes(minimumBufferBytes: Int): Int {
    return maxOf(
        minimumBufferBytes,
        (PLAYBACK_WRITE_AHEAD_FRAMES * PCM_BYTES_PER_SAMPLE).toInt(),
    )
}

internal fun playbackStartThresholdFrames(bufferCapacityFrames: Int, minimumBufferBytes: Int): Int {
    require(bufferCapacityFrames > 0)
    require(minimumBufferBytes > 0)
    // One Opus frame can be shorter than the platform's initial output quantum.
    val minimumFrames = (minimumBufferBytes.toLong() + PCM_BYTES_PER_SAMPLE - 1) / PCM_BYTES_PER_SAMPLE
    return minOf(bufferCapacityFrames.toLong(), PLAYBACK_WRITE_AHEAD_FRAMES,
        maxOf(AudioConstants.PLAYBACK_SAMPLES_PER_FRAME.toLong(), minimumFrames)).toInt()
}
