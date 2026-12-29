// Wraps libopus with a constrained-VBR encoder, a 48 kHz decoder, and packet-loss concealment.
package app.zenptt

object AudioConstants {
    const val SAMPLE_RATE = 16_000
    const val PLAYBACK_SAMPLE_RATE = 48_000
    const val FRAME_DURATION_MS = 20
    const val SAMPLES_PER_FRAME = SAMPLE_RATE * FRAME_DURATION_MS / 1000
    const val PCM_BYTES_PER_FRAME = SAMPLES_PER_FRAME * 2
    const val PLAYBACK_SAMPLES_PER_FRAME = PLAYBACK_SAMPLE_RATE * FRAME_DURATION_MS / 1000
    const val PLAYBACK_PCM_BYTES_PER_FRAME = PLAYBACK_SAMPLES_PER_FRAME * 2
}

internal const val OPUS_BITRATE = 16_000
internal const val OPUS_CONSTRAINED_VBR = true

internal object NativeOpus {
    init {
        System.loadLibrary("zenptt_opus")
    }

    external fun encoderCreate(sampleRate: Int): Long
    external fun encoderConfigure(handle: Long, bitrate: Int, constrainedVbr: Boolean)
    external fun encoderEncode(handle: Long, pcm: ByteArray, frameSamples: Int, maxPacketBytes: Int): ByteArray
    external fun encoderDestroy(handle: Long)
    external fun decoderCreate(sampleRate: Int): Long
    external fun decoderDecode(handle: Long, packet: ByteArray?, frameSamples: Int, maxPacketBytes: Int): ByteArray?
    external fun decoderReset(handle: Long)
    external fun decoderDestroy(handle: Long)
}

class OpusEncoder : AutoCloseable {
    private var handle = NativeOpus.encoderCreate(AudioConstants.SAMPLE_RATE)

    init {
        NativeOpus.encoderConfigure(handle, OPUS_BITRATE, OPUS_CONSTRAINED_VBR)
    }

    fun encode(pcm: ByteArray): List<ByteArray> {
        require(pcm.size == AudioConstants.PCM_BYTES_PER_FRAME)
        check(handle != 0L)
        return listOf(NativeOpus.encoderEncode(handle, pcm, AudioConstants.SAMPLES_PER_FRAME, AudioFrameCodec.MAX_OPUS_PACKET_BYTES))
    }

    override fun close() {
        val closing = handle
        handle = 0
        if (closing != 0L) NativeOpus.encoderDestroy(closing)
    }

}

internal class InvalidOpusPacket : IllegalArgumentException("Invalid 20 ms Opus packet")

class OpusDecoder : AutoCloseable {
    private var handle = NativeOpus.decoderCreate(AudioConstants.PLAYBACK_SAMPLE_RATE)

    fun decode(packet: ByteArray): List<ByteArray> {
        if (packet.isEmpty() || packet.size > AudioFrameCodec.MAX_OPUS_PACKET_BYTES) throw InvalidOpusPacket()
        check(handle != 0L)
        val pcm = NativeOpus.decoderDecode(
            handle, packet, AudioConstants.PLAYBACK_SAMPLES_PER_FRAME, AudioFrameCodec.MAX_OPUS_PACKET_BYTES,
        ) ?: throw InvalidOpusPacket()
        return listOf(pcm)
    }

    fun decodeLoss(frameCount: Int): List<ByteArray> {
        require(frameCount > 0)
        check(handle != 0L)
        return List(frameCount) {
            checkNotNull(NativeOpus.decoderDecode(
                handle, null, AudioConstants.PLAYBACK_SAMPLES_PER_FRAME, AudioFrameCodec.MAX_OPUS_PACKET_BYTES,
            ))
        }
    }

    fun reset() {
        check(handle != 0L)
        NativeOpus.decoderReset(handle)
    }

    override fun close() {
        val closing = handle
        handle = 0
        if (closing != 0L) NativeOpus.decoderDestroy(closing)
    }
}
