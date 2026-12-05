// Owns microphone warm-up, grant cues, Opus encoding, and paced delivery of captured frames.
// Opens AudioRecord only after the floor grant and verifies its input against the communication route.
package app.zenptt

import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioTrack
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.SystemClock
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import java.util.concurrent.atomic.AtomicBoolean

enum class AudioCaptureFailure {
    RouteUnavailable,
    RecorderUnavailable,
    RecorderRead,
    Codec,
    Transport,
    ProducerLimit,
}

internal class AudioFramePacer(
    private val frameDurationMs: Long = AudioConstants.FRAME_DURATION_MS.toLong(),
) {
    private var nextFrameAtMs: Long? = null

    fun delayBeforeFrame(nowMs: Long): Long =
        ((nextFrameAtMs ?: nowMs) - nowMs).coerceAtLeast(0)

    fun frameStarted(nowMs: Long) {
        nextFrameAtMs = nowMs + frameDurationMs
    }
}

// Android may switch between built-in microphone ports on the selected phone route.
internal fun captureInputMatches(expectedType: Int, actualType: Int?, sameDevice: Boolean): Boolean =
    actualType == expectedType && (expectedType == AudioDeviceInfo.TYPE_BUILTIN_MIC || sameDevice)

internal class AudioCapture(
    private val routeController: AudioRouteController,
    private val recordDiagnostic: (String) -> Unit,
    private val routeFailure: (String, Int?, Int?) -> Unit,
    private val observeLifecycle: (AudioLifecycleObservation) -> Unit = {},
    private val beforeEncode: (ByteArray) -> Unit = {},
) {
    @Volatile var canProduce: () -> Boolean = { true }
    private val active = AtomicBoolean(false)
    private val granted = AtomicBoolean(false)
    private val capturing = AtomicBoolean(false)
    private val recorderLock = Any()
    private var blockingReader: AudioRecord? = null
    private var traceCaptureId = 0L

    fun prepareForRequest() {
        traceCaptureId = V5CaptureTrace.nextCaptureId()
        DetailedTrace.emit(TraceEvent.Capture) { TraceFacts(operation = traceCaptureId, reason = TraceReason.Start) }
        V5CaptureTrace.emit("capture_prepared") { mapOf("capture_id" to traceCaptureId) }
        granted.set(false)
        active.set(true)
    }

    fun grant() {
        granted.set(true)
    }

    fun requestStop() {
        DetailedTrace.emit(TraceEvent.Capture) { TraceFacts(operation = traceCaptureId, reason = TraceReason.Stop) }
        V5CaptureTrace.emit("capture_stop_requested") { mapOf("capture_id" to traceCaptureId) }
        active.set(false)
        granted.set(false)
        // Interrupt an in-flight read. The capture thread owns final recorder cleanup.
        synchronized(recorderLock) { runCatching { blockingReader?.stop() } }
    }

    fun isCapturing(): Boolean = capturing.get()

    suspend fun run(
        sender: (ByteArray) -> Boolean,
        grantToneCount: () -> Int,
    ): AudioCaptureFailure? {
        while (currentCoroutineContext().isActive && active.get() && !granted.get()) {
            delay(GRANT_POLL_INTERVAL_MS)
        }
        if (!currentCoroutineContext().isActive || !active.get()) return null

        // Resolve an available physical input before recorder creation updates the port cache.
        val inputBeforeRecord = routeController.preferredInput()
        if (!currentCoroutineContext().isActive || !active.get()) return null
        val minimum = AudioRecord.getMinBufferSize(
            AudioConstants.SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        )
        val recorder = try {
            AudioRecord.Builder()
                .setAudioSource(MediaRecorder.AudioSource.VOICE_COMMUNICATION)
                .setAudioFormat(
                    AudioFormat.Builder()
                        .setSampleRate(AudioConstants.SAMPLE_RATE)
                        .setChannelMask(AudioFormat.CHANNEL_IN_MONO)
                        .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                        .build(),
                )
                .setBufferSizeInBytes(maxOf(minimum, AudioConstants.PCM_BYTES_PER_FRAME * 2))
                .build()
        } catch (_: SecurityException) {
            recordDiagnostic("capture recorder_permission_denied")
            active.set(false)
            return AudioCaptureFailure.RecorderUnavailable
        }
        if (recorder.state != AudioRecord.STATE_INITIALIZED) {
            recordDiagnostic("capture recorder_not_initialized min_buffer=$minimum")
            recorder.release()
            active.set(false)
            return AudioCaptureFailure.RecorderUnavailable
        }
        // The communication route selects its matching input for VOICE_COMMUNICATION.
        // Overriding it here recreates the idle recorder before the actual route check.
        // Some routes expose the input only during activation; retain that late lookup.
        val expectedInput = inputBeforeRecord ?: routeController.preferredInput()
        if (expectedInput == null) {
            recorder.release()
            routeFailure("preparing", null, null)
            return AudioCaptureFailure.RouteUnavailable
        }
        if (!active.get()) {
            recorder.release()
            return null
        }

        capturing.set(true)
        val recorderSampleRate = recorder.sampleRate
        var captureStartedAtMs: Long? = null
        var sentFrames = 0L
        return try {
            OpusEncoder().use { encoder ->
                val preparationFailure = prepareRecorder(recorder, expectedInput, grantToneCount)
                if (preparationFailure != null) return preparationFailure
                if (!currentCoroutineContext().isActive || !active.get()) return null
                recordDiagnostic(
                    "capture granted buffered=0",
                )

                val pcm = ByteArray(AudioConstants.PCM_BYTES_PER_FRAME)
                val pacer = AudioFramePacer()
                captureStartedAtMs = SystemClock.elapsedRealtime()
                while (currentCoroutineContext().isActive && active.get()) {
                    val count = readWhileActive(recorder, pcm) ?: break
                    V5CaptureTrace.emit("record_read_complete") {
                        mapOf("capture_id" to traceCaptureId, "pcm_bytes" to count)
                    }
                    if (!active.get()) return null
                    verifyInput(recorder, expectedInput, "transmitting")?.let { return it }
                    if (count < 0) return AudioCaptureFailure.RecorderRead
                    if (count != pcm.size) continue
                    if (!currentCoroutineContext().isActive || !active.get()) break
                    var paceDelayMs = pacer.delayBeforeFrame(SystemClock.elapsedRealtime())
                    while (paceDelayMs > 0) {
                        delay(paceDelayMs)
                        paceDelayMs = pacer.delayBeforeFrame(SystemClock.elapsedRealtime())
                    }
                    if (!currentCoroutineContext().isActive || !active.get()) break
                    if (!canProduce()) return AudioCaptureFailure.ProducerLimit
                    // Encoding already started: deliver its ready tail before stop completion freezes F.
                    V5CaptureTrace.emit("encoder_started") {
                        mapOf("capture_id" to traceCaptureId, "produced_index" to sentFrames)
                    }
                    // A delayed wake must not shorten the interval before the next frame.
                    pacer.frameStarted(SystemClock.elapsedRealtime())
                    // Instrumentation can inject PCM and hold this already-admitted
                    // frame across stop. Run outside the trace observer's lock.
                    beforeEncode(pcm)
                    encoder.encode(pcm).forEach { packet ->
                        V5CaptureTrace.emit("encoder_ready") {
                            mapOf("capture_id" to traceCaptureId, "produced_index" to sentFrames,
                                "packet_sha256" to V5CaptureTrace.packetHash(packet))
                        }
                        DetailedTrace.emit(TraceEvent.EncoderReady) { TraceFacts(operation = traceCaptureId, first = sentFrames, bytes = packet.size.toLong()) }
                        val accepted = sender(packet)
                        V5CaptureTrace.emit("encoder_callback_returned") {
                            mapOf("capture_id" to traceCaptureId, "produced_index" to sentFrames,
                                "accepted" to accepted)
                        }
                        if (!accepted) return AudioCaptureFailure.Transport
                        sentFrames += 1
                    }
                }
            }
            null
        } catch (error: CancellationException) {
            throw error
        } catch (error: Exception) {
            recordDiagnostic("capture failure ${error.javaClass.simpleName}:${error.message}")
            AudioCaptureFailure.Codec
        } finally {
            runCatching { recorder.stop() }
            recorder.release()
            observeLifecycle(AudioLifecycleObservation.CaptureReleased)
            capturing.set(false)
            DetailedTrace.emit(TraceEvent.CaptureStopped) { TraceFacts(operation = traceCaptureId, count = sentFrames) }
            V5CaptureTrace.emit("capture_released") {
                mapOf("capture_id" to traceCaptureId, "accepted_frames" to sentFrames)
            }
            active.set(false)
            granted.set(false)
            val elapsedMs = captureStartedAtMs?.let {
                (SystemClock.elapsedRealtime() - it).coerceAtLeast(0)
            } ?: 0
            recordDiagnostic(
                "capture stopped frames=$sentFrames elapsed=${elapsedMs}ms " +
                    "recorder_rate=$recorderSampleRate",
            )
        }
    }

    private fun readWhileActive(recorder: AudioRecord, buffer: ByteArray): Int? {
        synchronized(recorderLock) {
            if (!active.get()) return null
            blockingReader = recorder
        }
        return try {
            recorder.read(buffer, 0, buffer.size, AudioRecord.READ_BLOCKING)
        } finally {
            synchronized(recorderLock) { blockingReader = null }
        }
    }

    private fun verifyInput(
        recorder: AudioRecord,
        expected: AudioDeviceInfo,
        stage: String,
    ): AudioCaptureFailure? {
        val actual = recorder.routedDevice
        if (captureInputMatches(expected.type, actual?.type, sameDevice = actual?.id == expected.id)) return null
        routeFailure(stage, expected.type, actual?.type)
        return AudioCaptureFailure.RouteUnavailable
    }

    private suspend fun prepareRecorder(
        recorder: AudioRecord,
        expectedInput: AudioDeviceInfo,
        grantToneCount: () -> Int,
    ): AudioCaptureFailure? {
        if (!active.get()) return null
        val startedAt = SystemClock.elapsedRealtime()
        val pcm = ByteArray(AudioConstants.PCM_BYTES_PER_FRAME)
        observeLifecycle(AudioLifecycleObservation.CaptureStarting)
        recorder.startRecording()
        if (!currentCoroutineContext().isActive || !active.get()) return null
        // Let native cue setup overlap the recorder's already required warm-up.
        val tone = grantTonePcm()
        val wake = tone.copyOf(tone.size * 3).also { tone.copyInto(it, tone.size * 2) }
        val track = voiceAudioTrackBuilder()
            .setTransferMode(AudioTrack.MODE_STATIC)
            .setBufferSizeInBytes(wake.size * Short.SIZE_BYTES)
            .build()
        try {
            while (active.get() && SystemClock.elapsedRealtime() - startedAt < CAPTURE_WARMUP_MS) {
                readWhileActive(recorder, pcm) ?: break
            }
            recordDiagnostic(
                "capture warmed_up duration=${SystemClock.elapsedRealtime() - startedAt}ms",
            )
            if (!currentCoroutineContext().isActive || !active.get()) return null
            verifyInput(recorder, expectedInput, "ready")?.let { return it }
            val count = grantToneCount()
            val cue = if (count == 2) wake else tone
            check(track.write(cue, 0, cue.size) == cue.size) { "Grant cue write failed" }
            if (!active.get()) return null
            recordDiagnostic("grant_tone started count=$count")
            try {
                track.play()
                val deadline = SystemClock.elapsedRealtime() + INDICATOR_DRAIN_TIMEOUT_MS
                while (active.get() && track.playbackHeadPosition < cue.size) {
                    check(SystemClock.elapsedRealtime() < deadline) { "Grant cue drain timed out" }
                    val read = readWhileActive(recorder, pcm) ?: break
                    if (read < 0 && active.get()) return AudioCaptureFailure.RecorderRead
                }
            } finally {
                recordDiagnostic("grant_tone ended")
            }
            return null
        } finally {
            track.release()
        }
    }

    private companion object {
        const val GRANT_POLL_INTERVAL_MS = 5L
        const val CAPTURE_WARMUP_MS = 100L
    }
}
