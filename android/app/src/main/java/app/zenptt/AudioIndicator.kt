// Generates and plays short local PTT service indicators on the communication route.
package app.zenptt

import android.media.AudioFormat
import android.media.AudioTrack
import android.os.SystemClock
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.delay
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlin.math.PI
import kotlin.math.exp
import kotlin.math.pow
import kotlin.math.roundToInt
import kotlin.math.sin

enum class AudioIndicator {
    ChannelFree,
    PttQueued,
    PttRejected,
    TransmissionInterrupted,
}

private const val GRANT_UNIT_MS = 100
private const val GRANT_LOW_HZ = 400.0
private const val GRANT_HIGH_HZ = 1200.0
private const val GRANT_AMPLITUDE = 0.8
private const val CHANNEL_FREE_HZ = 680.0
private const val CHANNEL_FREE_AMPLITUDE = 0.22
private const val REJECTED_HZ = 360.0
private const val REJECTED_AMPLITUDE = 0.35
private const val INTERRUPTED_START_HZ = 700.0
private const val INTERRUPTED_END_HZ = 350.0
private const val INTERRUPTED_AMPLITUDE = 0.45
private const val CHANNEL_FREE_MS = 40
private const val REJECTED_TONE_MS = 70
private const val REJECTED_GAP_MS = 50
private const val INTERRUPTED_MS = 220

internal fun grantTonePcm(): ShortArray = tone(GRANT_UNIT_MS, GRANT_AMPLITUDE) { index, _ ->
    val phase = 2.0 * PI * index / AudioConstants.PLAYBACK_SAMPLE_RATE
    (sin(GRANT_LOW_HZ * phase) + sin(GRANT_HIGH_HZ * phase)) / 2.0
}

internal fun audioIndicatorPcm(indicator: AudioIndicator): ShortArray = when (indicator) {
    AudioIndicator.ChannelFree -> dampedTone(CHANNEL_FREE_HZ, CHANNEL_FREE_MS, CHANNEL_FREE_AMPLITUDE)
    AudioIndicator.PttQueued -> woodenTap()
    AudioIndicator.PttRejected -> sequence(
        sineTone(REJECTED_HZ, REJECTED_TONE_MS, REJECTED_AMPLITUDE),
        silence(REJECTED_GAP_MS),
        sineTone(REJECTED_HZ, REJECTED_TONE_MS, REJECTED_AMPLITUDE),
    )
    AudioIndicator.TransmissionInterrupted -> sweptTone(INTERRUPTED_START_HZ, INTERRUPTED_END_HZ, INTERRUPTED_MS, INTERRUPTED_AMPLITUDE)
}

internal class AudioIndicatorPlayer(
    private val routeController: AudioRouteController,
    private val recordDiagnostic: (String) -> Unit,
) {
    private val mutex = Mutex()
    private val tapPcm = audioIndicatorPcm(AudioIndicator.PttQueued)
    private val rejectedPcm = audioIndicatorPcm(AudioIndicator.PttRejected)

    // Only idle tracks are retained. Closing a hold never interrupts its active tap.
    internal class QueuedHold {
        val schedule = QueuedCueSchedule()
        private var idle: AudioTrack? = null
        private var closed = false
        @Volatile var acceptsTaps = true
            private set

        fun finishTaps() { acceptsTaps = false }

        @Synchronized fun take(): AudioTrack? = idle.also { idle = null }
        @Synchronized fun keep(track: AudioTrack) {
            if (closed) track.release() else idle = track
        }
        @Synchronized fun close() {
            closed = true
            take()?.release()
        }
    }

    suspend fun play(indicator: AudioIndicator) = play(indicator, null)

    suspend fun play(indicator: AudioIndicator, hold: QueuedHold?) = mutex.withLock {
        recordDiagnostic("indicator preparing type=${indicator.name}")
        check(routeController.prepare("indicator", newPhrase = false)) {
            "Audio indicator route is unavailable"
        }
        recordDiagnostic("indicator route_ready type=${indicator.name}")
        val pcm = when (indicator) {
            AudioIndicator.PttQueued -> tapPcm
            AudioIndicator.PttRejected -> rejectedPcm
            else -> audioIndicatorPcm(indicator)
        }
        val pcmBytes = pcm.size * Short.SIZE_BYTES
        val idle = hold?.take()
        val track = idle ?: createTrack(if (hold == null) pcmBytes else rejectedPcm.size * Short.SIZE_BYTES)
        if (track.state != AudioTrack.STATE_INITIALIZED) {
            track.release()
            error("Audio indicator track is unavailable buffer=$pcmBytes mode=stream")
        }
        var reusable = false
        try {
            val acquisition = if (idle == null) "track_created" else "track_reused"
            recordDiagnostic("indicator $acquisition type=${indicator.name}")
            // The communication route already selects voice output. Overriding an idle
            // track recreates it; verify its actual route after play below instead.
            val capacityFrames = track.bufferCapacityInFrames
            check(capacityFrames > 0) { "Audio indicator buffer capacity is unavailable" }
            val requestedThresholdFrames = pcm.size.coerceAtMost(capacityFrames).coerceAtLeast(1)
            val actualThresholdFrames = track.setStartThresholdInFrames(requestedThresholdFrames)
            check(actualThresholdFrames > 0) {
                "Audio indicator start threshold is unavailable: $actualThresholdFrames"
            }
            val primedPcm = if (actualThresholdFrames > pcm.size) {
                pcm.copyOf(actualThresholdFrames)
            } else {
                pcm
            }
            var written = 0
            while (written < primedPcm.size) {
                val count = track.write(
                    primedPcm, written, primedPcm.size - written, AudioTrack.WRITE_BLOCKING,
                )
                check(count > 0) {
                    "Audio indicator write failed: $count at $written/${primedPcm.size}"
                }
                written += count
            }
            recordDiagnostic(
                "indicator prepared type=${indicator.name} capacity=$capacityFrames " +
                    "buffer=${track.bufferSizeInFrames} threshold=$actualThresholdFrames " +
                    "audible=${pcm.size} primed=${primedPcm.size}",
            )
            val startedAt = SystemClock.elapsedRealtime()
            if (indicator == AudioIndicator.PttQueued && hold?.acceptsTaps == false) return@withLock
            track.play()
            recordDiagnostic("indicator play_returned type=${indicator.name}")
            check(routeController.verifyOutput { track.routedDevice }) { "Indicator output did not match" }
            recordDiagnostic(
                "indicator started type=${indicator.name} " +
                    "routed=${routeController.deviceSummary(track.routedDevice)}",
            )
            val drained = withTimeoutOrNull(INDICATOR_DRAIN_TIMEOUT_MS) {
                while (track.playbackHeadPosition < pcm.size) delay(DRAIN_POLL_INTERVAL_MS)
                true
            } ?: false
            val playbackHead = track.playbackHeadPosition
            recordDiagnostic(
                "indicator drain type=${indicator.name} written=$written head=$playbackHead " +
                    "underruns=${track.underrunCount} completed=$drained " +
                    "elapsed=${SystemClock.elapsedRealtime() - startedAt}ms",
            )
            check(drained) {
                "Audio indicator drain timed out: $playbackHead/${pcm.size}"
            }
            if (hold != null) {
                track.pause()
                track.flush()
                reusable = true
            }
        } catch (error: CancellationException) {
            throw error
        } finally {
            if (reusable) requireNotNull(hold).keep(track) else {
                runCatching { track.stop() }
                track.release()
            }
            recordDiagnostic("indicator ended type=${indicator.name}")
        }
    }

    private fun createTrack(pcmBytes: Int): AudioTrack {
        val minimum = AudioTrack.getMinBufferSize(
            AudioConstants.PLAYBACK_SAMPLE_RATE, AudioFormat.CHANNEL_OUT_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        )
        return voiceAudioTrackBuilder().setBufferSizeInBytes(maxOf(minimum, pcmBytes)).build()
    }
}

private fun woodenTap(): ShortArray {
    val size = samples(WOOD_TAP_DURATION_MS)
    val attackSamples = samples(WOOD_TAP_ATTACK_MS).coerceAtLeast(1)
    val transientSamples = samples(WOOD_TAP_TRANSIENT_MS).coerceAtLeast(1)
    var lowPhase = 0.0
    var highPhase = 0.0
    var noiseState = 0x13579BDF
    return ShortArray(size) { index ->
        val progress = if (size <= 1) 1.0 else index.toDouble() / (size - 1)
        val attack = (index.toDouble() / attackSamples).coerceIn(0.0, 1.0)
        val decay = exp(-WOOD_TAP_DECAY * progress)
        val resonances = 0.7 * sin(lowPhase) + 0.3 * sin(highPhase)
        lowPhase += 2.0 * PI * WOOD_TAP_LOW_FREQUENCY_HZ / AudioConstants.PLAYBACK_SAMPLE_RATE
        highPhase += 2.0 * PI * WOOD_TAP_HIGH_FREQUENCY_HZ / AudioConstants.PLAYBACK_SAMPLE_RATE
        noiseState = noiseState * 1103515245 + 12345
        val noise = (((noiseState ushr 16) and 0x7fff) / 16383.5 - 1.0)
        val transient = if (index < transientSamples) {
            WOOD_TAP_NOISE_WEIGHT * noise * (1.0 - index.toDouble() / transientSamples)
        } else {
            0.0
        }
        val endpoint = if (index == size - 1) 0.0 else 1.0
        val normalized = (resonances + transient) / (1.0 + WOOD_TAP_NOISE_WEIGHT)
        (normalized * attack * decay * endpoint * WOOD_TAP_AMPLITUDE * Short.MAX_VALUE)
            .roundToInt()
            .coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt())
            .toShort()
    }
}

private fun dampedTone(frequencyHz: Double, durationMs: Int, amplitude: Double): ShortArray {
    val size = samples(durationMs)
    val attackSamples = samples(DRY_ATTACK_MS).coerceAtMost(size / 2)
    var phase = 0.0
    return ShortArray(size) { index ->
        val attack = if (attackSamples == 0 || index >= attackSamples) {
            1.0
        } else {
            index.toDouble() / attackSamples
        }
        val decayProgress = if (size <= 1) 1.0 else index.toDouble() / (size - 1)
        val envelope = attack * (1.0 - decayProgress).pow(2)
        val sample = sin(phase)
        phase += 2.0 * PI * frequencyHz / AudioConstants.PLAYBACK_SAMPLE_RATE
        (sample * envelope * amplitude * Short.MAX_VALUE)
            .roundToInt()
            .coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt())
            .toShort()
    }
}

private fun sineTone(frequencyHz: Double, durationMs: Int, amplitude: Double): ShortArray {
    var phase = 0.0
    return tone(durationMs, amplitude) { _, _ ->
        val sample = sin(phase)
        phase += 2.0 * PI * frequencyHz / AudioConstants.PLAYBACK_SAMPLE_RATE
        sample
    }
}

private fun sweptTone(
    startFrequencyHz: Double,
    endFrequencyHz: Double,
    durationMs: Int,
    amplitude: Double,
): ShortArray {
    var phase = 0.0
    return tone(durationMs, amplitude) { index, size ->
        val progress = if (size <= 1) 1.0 else index.toDouble() / (size - 1)
        val frequency = startFrequencyHz + (endFrequencyHz - startFrequencyHz) * progress
        val sample = sin(phase)
        phase += 2.0 * PI * frequency / AudioConstants.PLAYBACK_SAMPLE_RATE
        sample
    }
}

private fun tone(
    durationMs: Int,
    amplitude: Double,
    sample: (index: Int, size: Int) -> Double,
): ShortArray {
    val size = samples(durationMs)
    val fadeSamples = samples(FADE_MS).coerceAtMost(size / 2)
    return ShortArray(size) { index ->
        val envelope = when {
            fadeSamples == 0 -> 1.0
            index < fadeSamples -> index.toDouble() / fadeSamples
            index >= size - fadeSamples -> (size - 1 - index).toDouble() / fadeSamples
            else -> 1.0
        }.coerceIn(0.0, 1.0)
        (sample(index, size) * envelope * amplitude * Short.MAX_VALUE)
            .roundToInt()
            .coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt())
            .toShort()
    }
}

private fun silence(durationMs: Int) = ShortArray(samples(durationMs))

private fun sequence(vararg parts: ShortArray): ShortArray {
    val result = ShortArray(parts.sumOf(ShortArray::size))
    var offset = 0
    parts.forEach { part ->
        part.copyInto(result, offset)
        offset += part.size
    }
    return result
}

private fun samples(durationMs: Int): Int =
    AudioConstants.PLAYBACK_SAMPLE_RATE * durationMs / 1_000

private const val FADE_MS = 5
private const val DRAIN_POLL_INTERVAL_MS = 5L
private const val DRY_ATTACK_MS = 1
internal const val INDICATOR_DRAIN_TIMEOUT_MS = 1_000L
private const val WOOD_TAP_DURATION_MS = 32
private const val WOOD_TAP_ATTACK_MS = 1
private const val WOOD_TAP_TRANSIENT_MS = 2
private const val WOOD_TAP_LOW_FREQUENCY_HZ = 1_200.0
private const val WOOD_TAP_HIGH_FREQUENCY_HZ = 1_900.0
private const val WOOD_TAP_NOISE_WEIGHT = 0.12
private const val WOOD_TAP_DECAY = 7.0
private const val WOOD_TAP_AMPLITUDE = 0.14
