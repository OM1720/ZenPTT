// Encodes and decodes timestamped v5 binary media envelopes with wire validation.
// Callers verify burst identity against session state before taking custody.
package app.zenptt

import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.UUID

enum class MediaDirection(val wireValue: Byte) { Uplink(1), Downlink(2) }

data class NetworkAudioEnvelope(
    val direction: MediaDirection,
    val burstId: String,
    val firstSequence: Long,
    val opusPackets: List<ByteArray>,
    val sourceTimestampsMs: List<Long>,
)

object AudioFrameCodec {
    const val HEADER_SIZE = 24
    const val ENTRY_SIZE = 10
    const val MAX_MESSAGE_BYTES = 4096
    const val MAX_OPUS_PACKET_BYTES = 1275
    const val MAX_FRAMES_PER_MESSAGE = 50
    const val MAX_SEQUENCE = 0xffffffffL
    const val MAX_SAFE_INTEGER = 9007199254740991L
    private const val VERSION: Byte = 5

    internal fun canAppendPacket(currentMessageBytes: Int, packetCount: Int, packet: ByteArray): Boolean {
        require(packet.size in 1..MAX_OPUS_PACKET_BYTES)
        return packetCount < MAX_FRAMES_PER_MESSAGE && currentMessageBytes + ENTRY_SIZE + packet.size <= MAX_MESSAGE_BYTES
    }

    fun encode(envelope: NetworkAudioEnvelope, maxFrames: Long = MAX_SEQUENCE): ByteArray {
        validate(envelope, maxFrames)
        val burst = UUID.fromString(envelope.burstId)
        return ByteBuffer.allocate(HEADER_SIZE + envelope.opusPackets.sumOf { ENTRY_SIZE + it.size })
            .order(ByteOrder.BIG_ENDIAN).put(VERSION).put(envelope.direction.wireValue)
            .putLong(burst.mostSignificantBits).putLong(burst.leastSignificantBits)
            .putInt(envelope.firstSequence.toInt()).putShort(envelope.opusPackets.size.toShort())
            .apply {
                envelope.opusPackets.forEachIndexed { index, packet ->
                    putLong(envelope.sourceTimestampsMs[index]).putShort(packet.size.toShort()).put(packet)
                }
            }.array()
    }

    fun validate(envelope: NetworkAudioEnvelope, maxFrames: Long = MAX_SEQUENCE) {
        require(envelope.firstSequence in 0..MAX_SEQUENCE)
        require(envelope.opusPackets.size in 1..MAX_FRAMES_PER_MESSAGE)
        require(envelope.firstSequence + envelope.opusPackets.size <= minOf(maxFrames, MAX_SEQUENCE))
        require(UUID.fromString(envelope.burstId).toString() == envelope.burstId)
        require(envelope.sourceTimestampsMs.size == envelope.opusPackets.size)
        require(envelope.sourceTimestampsMs.all { it in 0..MAX_SAFE_INTEGER })
        require(envelope.sourceTimestampsMs.zipWithNext().all { (a, b) -> a <= b })
        require(envelope.opusPackets.all { it.size in 1..MAX_OPUS_PACKET_BYTES })
        require(HEADER_SIZE + envelope.opusPackets.sumOf { ENTRY_SIZE + it.size } <= MAX_MESSAGE_BYTES)
    }

    fun decode(message: ByteArray, expectedDirection: MediaDirection? = null, maxFrames: Long = MAX_SEQUENCE): NetworkAudioEnvelope {
        require(message.size in (HEADER_SIZE + ENTRY_SIZE + 1)..MAX_MESSAGE_BYTES)
        val buffer = ByteBuffer.wrap(message).order(ByteOrder.BIG_ENDIAN)
        require(buffer.get() == VERSION)
        val wireDirection = buffer.get()
        val direction = MediaDirection.entries.firstOrNull { it.wireValue == wireDirection }
            ?: throw IllegalArgumentException("Invalid media direction")
        require(expectedDirection == null || direction == expectedDirection)
        val burstId = UUID(buffer.long, buffer.long).toString()
        val firstSequence = buffer.int.toLong() and MAX_SEQUENCE
        val count = buffer.short.toInt() and 0xffff
        require(count in 1..MAX_FRAMES_PER_MESSAGE)
        val packets = ArrayList<ByteArray>(count)
        val timestamps = ArrayList<Long>(count)
        repeat(count) {
            require(buffer.remaining() >= ENTRY_SIZE)
            timestamps += buffer.long.also { require(it in 0..MAX_SAFE_INTEGER) }
            val size = buffer.short.toInt() and 0xffff
            require(size in 1..MAX_OPUS_PACKET_BYTES && buffer.remaining() >= size)
            packets += ByteArray(size).also(buffer::get)
        }
        require(!buffer.hasRemaining())
        return NetworkAudioEnvelope(direction, burstId, firstSequence, packets, timestamps).also { validate(it, maxFrames) }
    }
}
