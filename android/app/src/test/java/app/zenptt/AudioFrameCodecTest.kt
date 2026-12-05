// Binary corpus covers literal bytes and limits; these retain encoder and codec-setting checks.
package app.zenptt
import org.junit.Assert.*
import org.junit.Test
class AudioFrameCodecTest {
    @Test fun fixedSixteenKilobitConstrainedVbr() { assertEquals(16000, OPUS_BITRATE); assertTrue(OPUS_CONSTRAINED_VBR) }
    @Test fun immutableLabelsAndExclusiveEndpoints() {
        val envelope = NetworkAudioEnvelope(MediaDirection.Uplink, "00112233-4455-6677-8899-aabbccddeeff", 0,
            listOf(byteArrayOf(1), byteArrayOf(2)), listOf(1000, 1020))
        val wire = AudioFrameCodec.encode(envelope)
        assertEquals(5, wire[0].toInt())
        assertEquals(listOf(1000L, 1020L), AudioFrameCodec.decode(wire).sourceTimestampsMs)
        assertThrows(IllegalArgumentException::class.java) { AudioFrameCodec.encode(envelope.copy(firstSequence = 0xfffffffe)) }
        assertThrows(IllegalArgumentException::class.java) { AudioFrameCodec.encode(envelope.copy(sourceTimestampsMs = listOf(1020, 1000))) }
        for (length in wire.indices) assertThrows(IllegalArgumentException::class.java) { AudioFrameCodec.decode(wire.copyOf(length)) }
        assertThrows(IllegalArgumentException::class.java) { AudioFrameCodec.decode(wire + byteArrayOf(0)) }
    }
}
