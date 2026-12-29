package app.zenptt

import android.media.AudioTimestamp
import android.media.AudioTrack
import android.util.Base64
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.FileOutputStream
import java.util.concurrent.atomic.AtomicReference
import kotlinx.serialization.json.*

internal class AndroidPresentationObserver(
    pipeline: AudioPipeline,
    private val custodyTrial: Boolean,
    private val measurePresentation: Boolean,
) {
    private val lock = Any()
    private val pcm = ByteArrayOutputStream()
    private var burst: String? = null
    private var error: String? = null
    private var firstDecodedNs: Long? = null
    private val timestamps = mutableListOf<JsonObject>()
    private var observedTrack: AudioTrack? = null
    private data class Span(val burst: String, val incarnation: String?, val firstByte: Int,
                            var nextByte: Int, var frames: Int)
    private val spans = mutableListOf<Span>()
    private val resets = mutableListOf<JsonObject>()
    // The capacity workload holds two31-second bursts before releasing playback.
    // Ordinary timing trials keep their existing5-second/one-burst/512-stamp limits.
    private val maxPcmBytes = 48_000 * 2 * if (custodyTrial) 75 else 5
    private val maxTimestamps = if (custodyTrial) 4096 else 512
    private val playback = AudioPipeline::class.java.getDeclaredField("playback").run {
        isAccessible = true; get(pipeline)
    }
    @Suppress("UNCHECKED_CAST")
    private val activeTrack = AudioPlayback::class.java.getDeclaredField("activeTrack").run {
        isAccessible = true; get(playback) as AtomicReference<AudioTrack?>
    }

    fun reset() = synchronized(lock) {
        check(activeTrack.get() == null) { "Previous playback track is still active" }
        pcm.reset(); burst = null; error = null; firstDecodedNs = null
        timestamps.clear(); observedTrack = null; spans.clear(); resets.clear()
    }

    fun trackActive() = activeTrack.get() != null

    fun underrunsAfterConsuming(sampleCount: Long): Int? {
        val track = activeTrack.get() ?: return null
        val head = track.playbackHeadPosition.toLong() and 0xffffffffL
        val count = track.underrunCount
        return count.takeIf { head >= sampleCount && activeTrack.get() === track }
    }

    fun observe(value: PlaybackObservation) = synchronized(lock) {
        if (value is PlaybackObservation.DecoderReset) {
            if (resets.size >= 8) error = error ?: "decoder_reset_overflow"
            else resets += buildJsonObject {
                put("burst", value.burstId); put("incarnation", value.incarnationId)
                put("atByte", pcm.size())
                if (measurePresentation) put("nanoTime", System.nanoTime())
            }
        }
        if (value !is PlaybackObservation.Pcm) return@synchronized
        if (!custodyTrial && burst != null && burst != value.burstId) error = error ?: "multiple_bursts"
        burst = value.burstId
        if (measurePresentation && firstDecodedNs == null) firstDecodedNs = System.nanoTime()
        if (pcm.size() + value.bytes.size > maxPcmBytes) error = error ?: "pcm_overflow"
        else {
            val last = spans.lastOrNull()
            if (last == null || last.burst != value.burstId || last.incarnation != value.incarnationId) {
                if (spans.size >= if (custodyTrial) 2 else 1) error = error ?: "burst_span_overflow"
                else spans += Span(value.burstId, value.incarnationId, pcm.size(), pcm.size(), 0)
            }
            pcm.write(value.bytes)
            spans.lastOrNull()?.let { it.nextByte = pcm.size(); it.frames++ }
        }
    }

    fun sample(): JsonObject = synchronized(lock) {
        val track = activeTrack.get()
        if (measurePresentation && track != null && burst != null) {
            if (observedTrack != null && observedTrack !== track) error = error ?: "track_replaced"
            observedTrack = track
            val timestamp = AudioTimestamp()
            val before = System.nanoTime()
            val valid = track.getTimestamp(timestamp)
            val after = System.nanoTime()
            val head = track.playbackHeadPosition.toLong() and 0xffffffffL
            val playState = track.playState
            val sampleRate = track.sampleRate
            val underruns = track.underrunCount
            // Retirement can occur between SDK getters. Retain the raw snapshot
            // and its owner fence so it cannot become a presentation sample.
            val ownerAfter = activeTrack.get()
            val ownership = when {
                ownerAfter === track -> "owned"
                ownerAfter == null -> "retired"
                else -> { error = error ?: "track_replaced"; "replaced" }
            }
            val snapshotAfter = System.nanoTime()
            if (timestamps.size >= maxTimestamps) error = error ?: "timestamp_overflow"
            else timestamps += buildJsonObject {
                put("valid", valid); put("beforeNs", before); put("afterNs", after)
                put("framePosition", timestamp.framePosition); put("nanoTime", timestamp.nanoTime)
                put("playbackHead", head); put("playState", playState); put("sampleRate", sampleRate)
                put("underruns", underruns)
                put("trackOwnershipAfter", ownership); put("snapshotAfterNs", snapshotAfter)
            }
        }
        buildJsonObject {
            put("burst", burst); put("error", error); put("pcmBytes", pcm.size())
            put("firstDecodedNs", firstDecodedNs); put("timestamps", timestamps.size)
        }
    }

    fun export(includePcm: Boolean = true): JsonObject = synchronized(lock) {
        buildJsonObject {
            put("state", sample()); put("timestamps", JsonArray(timestamps.toList()))
            if (measurePresentation) put("timestampMethod", "audio-track-owned-snapshot-v1")
            if (includePcm) {
                check(!custodyTrial) { "Custody PCM uses the owned bounded file export" }
                put("pcmS16le48k", Base64.encodeToString(pcm.toByteArray(), Base64.NO_WRAP))
            }
            put("decoderResets", JsonArray(resets.toList()))
            put("spans", JsonArray(spans.map { span -> buildJsonObject {
                put("burst", span.burst); put("incarnation", span.incarnation)
                put("firstByte", span.firstByte); put("nextByte", span.nextByte); put("frames", span.frames)
            } }))
        }
    }

    fun writePcm(file: File) = synchronized(lock) {
        check(custodyTrial && pcm.size() <= maxPcmBytes && file.createNewFile())
        FileOutputStream(file).use { output -> pcm.writeTo(output); output.fd.sync() }
        check(file.length() == pcm.size().toLong())
    }
}
