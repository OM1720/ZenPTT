// Focused coordinator boundaries missing from the legacy harness; all waits use virtual time.
package app.zenptt

import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.*
import org.junit.Assert.*
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class ProtocolV5IntegrationBoundaryTest {
    private val burst = "00112233-4455-6677-8899-aabbccddeeff"
    private class Store : ConnectionPreferences {
        override fun load() = DEFAULT_SERVER_ADDRESS
        override fun save(value: String) = Unit
    }
    private class Connection : ConnectionClient {
        val events = mutableListOf<String>()
        val listens = mutableListOf<Pair<Long, Long>>()
        override fun connect(address: String, channel: String, listener: ConnectionListener) = Unit
        override fun disconnect() { events += "disconnect" }
        override fun requestPtt(requestId: String) = true
        override fun sendAudio(message: ByteArray): Boolean { events += "media"; return true }
        override fun skipAudio(burstId: String, nextSequence: Long): Boolean { events += "skip:$nextSequence"; return true }
        override fun finishBurst(burstId: String, finalNextSequence: Long): Boolean { events += "end:$finalNextSequence"; return true }
        override fun listen(burstIndex: Long, nextSequence: Long): Boolean { listens += burstIndex to nextSequence; return true }
    }
    private class Audio : AudioGate {
        var producer: ((ByteArray) -> Boolean)? = null
        var consume: (() -> Unit)? = null
        var drain: (() -> Unit)? = null
        var queued = 0
        var closed = 0
        override fun start(sender: (ByteArray) -> Boolean) { producer = sender }
        override fun stop(onStopped: () -> Unit) = onStopped()
        override fun play(burstId: String, message: ByteArray) = false
        override fun play(burstId: String, message: ByteArray, consumed: () -> Unit, lost: (String) -> Unit): Boolean {
            queued++; consume = { queued--; consumed() }; return true
        }
        override fun playbackQueuedFrames() = queued
        override fun incomingTransmissionEnded(onPlaybackDrained: () -> Unit) { drain = onPlaybackDrained }
        override fun close() { closed++ }
    }
    private fun snapshot(generation: Int = 1, floor: FloorSnapshot? = null) = ControlEvent.Snapshot(
        testSnapshot("ROOM1", "member", "token", generation, "incarnation", 0, 2, 0, 0, AudioPolicy.Default, floor),
    )
    @Test fun continuousListenRegistersAgainEvenAtTheSameResetCursor() = runTest {
        val connection = Connection(); val audio = Audio()
        val vm = ChannelViewModel(Store(), connection, audio, diagnostics = Diagnostics { testScheduler.currentTime }, runtimeContext = StandardTestDispatcher(testScheduler), nowMs = { testScheduler.currentTime })
        vm.setChannelCode("ROOM1"); vm.connect(); vm.onControl(snapshot())
        vm.onControl(ControlEvent.BurstStarted(burst, 0))
        vm.onAudio(AudioFrameCodec.encode(testEnvelope(MediaDirection.Downlink, burst, 0, listOf(byteArrayOf(1)))))
        vm.onControl(testSealed(burst, 0, 1, "complete")); runCurrent()
        assertEquals(listOf(0L to 0L), connection.listens)
        vm.onControl(ControlEvent.ListenReset(1, 0, "expired"))
        vm.onControl(ControlEvent.ListenReset(1, 0, "expired"))
        assertEquals(listOf(0L to 0L, 1L to 0L, 1L to 0L), connection.listens)
        audio.consume!!(); advanceTimeBy(10); runCurrent()
        assertNotNull(audio.drain)
        audio.drain!!(); vm.close(); runCurrent()
    }
    @Test fun pendingSkipPrecedesEveryReplayUntilAckAndFStillCountsExpiredFrames() = runTest {
        var now = 0L
        val connection = Connection(); val audio = Audio()
        val vm = ChannelViewModel(Store(), connection, audio, diagnostics = Diagnostics { now }, runtimeContext = StandardTestDispatcher(testScheduler), nowMs = { now })
        vm.setChannelCode("ROOM1"); vm.connect(); vm.onControl(snapshot()); vm.pttDown()
        vm.onControl(testGrant("1", burst, 0, 20000)); audio.producer!!(byteArrayOf(1))
        now = 6000; audio.producer!!(byteArrayOf(2))
        connection.events.clear()
        vm.onReconnecting(1)
        vm.onControl(snapshot(2, testFloor(burst, 0, true).copy(leaseExpiresAtMs = 20000)))
        assertEquals(listOf("skip:1", "media"), connection.events.take(2))
        connection.events.clear(); vm.runSchedulerTickForTest()
        assertEquals("skip:1", connection.events.first())
        vm.onControl(ControlEvent.UplinkAck(burst, 1, 20000))
        connection.events.clear(); vm.pttUp()
        assertFalse(connection.events.any { it.startsWith("skip:") }); assertTrue("end:2" in connection.events)
        vm.close(); runCurrent()
    }
    @Test fun viewModelCloseWaitsForCustodyConsumptionAndClosesOnlyOnce() = runTest {
        val runtime = kotlinx.coroutines.SupervisorJob()
        val audio = Audio(); val vm = ChannelViewModel(Store(), Connection(), audio,
            diagnostics = Diagnostics { testScheduler.currentTime }, runtimeContext = runtime + StandardTestDispatcher(testScheduler), nowMs = { testScheduler.currentTime })
        try {
        vm.setChannelCode("ROOM1"); vm.connect(); vm.onControl(snapshot())
        vm.onControl(ControlEvent.BurstStarted(burst, 0))
        vm.onAudio(AudioFrameCodec.encode(testEnvelope(MediaDirection.Downlink, burst, 0, listOf(byteArrayOf(1)))))
        vm.onControl(testSealed(burst, 0, 1, "complete")); runCurrent()
        vm.close(); runCurrent(); assertEquals(0, audio.closed); assertEquals(1, audio.queued)
        audio.consume!!(); advanceTimeBy(10); runCurrent()
        assertNotNull(audio.drain)
        audio.drain!!(); runCurrent()
        assertEquals(1, audio.closed); vm.close(); assertEquals(1, audio.closed)
        assertFalse(vm.pttDown())
        } finally {
            vm.close(); runtime.cancel(); runCurrent()
        }
    }
}
