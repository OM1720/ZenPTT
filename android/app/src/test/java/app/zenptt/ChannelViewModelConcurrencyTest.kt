// Checks coordination of settings, PTT, transport recovery, audio custody, and UI state.
// Uses fake collaborators to cover stale callbacks, exact deadlines, and terminal ordering.
package app.zenptt

import app.zenptt.headset.*

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import java.io.IOException
import java.util.Collections
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import kotlin.concurrent.thread
import org.junit.Test
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest

// Observe actual JVM monitor contention while the owner is held at a test barrier.
class ChannelViewModelConcurrencyTest {
    private fun awaitContention(contender: Thread, method: String) {
        val deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(2)
        while (contender.isAlive && System.nanoTime() < deadline) {
            if (contender.state == Thread.State.BLOCKED) {
                val frame = contender.stackTrace.firstOrNull()
                if (frame?.className == ChannelViewModel::class.java.name && frame.methodName == method) return
            }
            Thread.yield()
        }
        throw AssertionError("Expected ${contender.name} to block in ChannelViewModel.$method")
    }
    @Test
    fun debugReportSerializesWithUplinkAcknowledgement() {
        val reading = CountDownLatch(1)
        val continueReading = CountDownLatch(1)
        val acknowledging = CountDownLatch(1)
        val acknowledged = CountDownLatch(1)
        val audio = RecordingCaptureAudio()
        val reports = Collections.synchronizedList(mutableListOf<String>())
        val failures = Collections.synchronizedList(mutableListOf<Throwable>())
        val viewModel = ChannelViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS), FakeConnection(), audio,
            ptt = PttSession { "1" }, diagnostics = Diagnostics { 0 },
            nowMs = {
                if (Thread.currentThread().name == "report-reader") {
                    reading.countDown()
                    check(continueReading.await(2, TimeUnit.SECONDS))
                }
                0L
            },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
        assertTrue(audio.send(byteArrayOf(7)))
        val reader = thread(name = "report-reader") {
            try { reports += viewModel.debugReport("test", "test") }
            catch (failure: Throwable) { failures += failure }
        }
        var writer: Thread? = null
        try {
            assertTrue(reading.await(2, TimeUnit.SECONDS))
            writer = thread {
                acknowledging.countDown()
                try { viewModel.onControl(testAck(OLD_BURST, 1)) }
                catch (failure: Throwable) { failures += failure }
                finally { acknowledged.countDown() }
            }
            assertTrue(acknowledging.await(2, TimeUnit.SECONDS))
            awaitContention(writer, "onControl")
            assertEquals(1L, acknowledged.count)
        } finally {
            continueReading.countDown()
            reader.join(2_000)
            writer?.join(2_000)
            viewModel.close()
        }
        assertFalse(reader.isAlive)
        assertFalse(writer?.isAlive == true)
        assertTrue(failures.toString(), failures.isEmpty())
        assertEquals(1, reports.size)
        assertTrue(reports.single().contains("ack_cursor:none:0"))
        assertEquals(0L, acknowledged.count)
    }

    @Test
    fun joinedBeforeReleaseRequestsThenImmediatelyReleasesPtt() {
        val requestEntered = CountDownLatch(1)
        val allowRequest = CountDownLatch(1)
        val connection = FakeConnection().apply {
            this.requestEntered = requestEntered
            this.allowRequest = allowRequest
        }
        val viewModel = ChannelViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        assertTrue(viewModel.pttDown())

        val joined = thread { viewModel.onControl(testSnapshot("ROOM1", 1)) }
        assertTrue(requestEntered.await(2, TimeUnit.SECONDS))
        val releaseStarted = CountDownLatch(1)
        val released = thread {
            releaseStarted.countDown()
            viewModel.pttUp()
        }
        assertTrue(releaseStarted.await(2, TimeUnit.SECONDS))
        awaitContention(released, "pttUp")
        assertEquals(0, connection.releaseCount)

        allowRequest.countDown()
        joined.join(2_000)
        released.join(2_000)

        assertFalse(joined.isAlive)
        assertFalse(released.isAlive)
        assertFalse(viewModel.state.value.pendingPtt)
        assertEquals(listOf("request", "release"), connection.pttEvents)
        assertFalse(viewModel.state.value.status == SessionStatus.Transmitting)
        viewModel.close()
    }

    @Test
    fun releaseBeforeJoinedFinishesCancelsPendingRequest() {
        val releaseEntered = CountDownLatch(1)
        val allowRelease = CountDownLatch(1)
        val audio = BlockingReleaseAudio(releaseEntered, allowRelease)
        val connection = FakeConnection()
        val viewModel = ChannelViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        assertTrue(viewModel.pttDown())

        val released = thread { viewModel.pttUp() }
        assertTrue(releaseEntered.await(2, TimeUnit.SECONDS))
        val joinedStarted = CountDownLatch(1)
        val joined = thread {
            joinedStarted.countDown()
            viewModel.onControl(testSnapshot("ROOM1", 1))
        }
        assertTrue(joinedStarted.await(2, TimeUnit.SECONDS))
        awaitContention(joined, "onControl")
        assertEquals(0, connection.requestCount)

        allowRelease.countDown()
        released.join(2_000)
        joined.join(2_000)

        assertFalse(released.isAlive)
        assertFalse(joined.isAlive)
        assertFalse(viewModel.state.value.pendingPtt)
        assertEquals(0, connection.requestCount)
        viewModel.close()
    }
    private class FakeStore(
        private val loaded: String,
        private val loadedTimeout: Int = DEFAULT_POWER_SAVE_TIMEOUT_MINUTES,
        private val loadedChannel: String? = null,
    ) : ConnectionPreferences {
        var saved: String? = null
        var savedChannel: String? = null
        var savedTimeout: Int? = null
        var savedBm008: Boolean? = null
        var savedPtt: HeadsetSettings? = null
        override fun load() = loaded
        override fun save(value: String) { saved = value }
        override fun loadLastChannel() = loadedChannel
        override fun saveLastChannel(value: String) { savedChannel = value }
        override fun loadPowerSaveTimeoutMinutes() = loadedTimeout
        override fun savePowerSaveTimeoutMinutes(value: Int) { savedTimeout = value }
        override fun saveHeadsetSettings(value: HeadsetSettings): Boolean {
            savedPtt = value
            savedBm008 = value.enabled && value.setup == HeadsetSetup.factory()
            return true
        }
    }

    private class FakeHealth(var result: Result<Unit>) : ServerHealthClient {
        var address: String? = null
        override fun check(address: String, callback: (Result<Unit>) -> Unit) {
            this.address = address
            callback(result)
        }
    }

    private class BlockingReleaseAudio(
        private val releaseEntered: CountDownLatch,
        private val allowRelease: CountDownLatch,
    ) : AudioGate {
        override fun start(sender: (ByteArray) -> Boolean) = Unit
        override fun stop(onStopped: () -> Unit) = onStopped()
        override fun play(burstId: String, message: ByteArray) = true
        override fun onPttReleased() {
            releaseEntered.countDown()
            assertTrue(allowRelease.await(2, TimeUnit.SECONDS))
        }
    }

    private class RecordingCaptureAudio(
    ) : AudioGate {
        var startCount = 0
        var grantCount = 0
        var stopCaptureCount = 0
        var queuedCueStarts = 0
        var queuedCueStops = 0
        val indicators = Collections.synchronizedList(mutableListOf<AudioIndicator>())
        private var sender: ((ByteArray) -> Boolean)? = null
        override fun start(sender: (ByteArray) -> Boolean) {
            startCount += 1
            this.sender = sender
        }
        override fun grantCapture() {
            grantCount += 1
        }
        override fun stopCapture(onStopped: () -> Unit) {
            stopCaptureCount += 1
            onStopped()
        }
        override fun stop(onStopped: () -> Unit) = onStopped()
        override fun play(burstId: String, message: ByteArray) = true
        override fun startQueuedCue() {
            queuedCueStarts += 1
            playIndicator(AudioIndicator.PttQueued)
        }
        override fun stopQueuedCue() {
            queuedCueStops += 1
        }
        override fun playIndicator(indicator: AudioIndicator, onComplete: () -> Unit) {
            indicators += indicator
            onComplete()
        }
        fun send(packet: ByteArray): Boolean = requireNotNull(sender).invoke(packet)
    }

    private class FakeConnection : ConnectionClient {
        var address: String? = null
        var channel: String? = null
        var connectCount = 0
        var disconnectCount = 0
        var requestCount = 0
        var releaseCount = 0
        @Volatile var acceptFinish = true
        var requestEntered: CountDownLatch? = null
        var allowRequest: CountDownLatch? = null
        val pttEvents = Collections.synchronizedList(mutableListOf<String>())
        val requestIds = mutableListOf<String>()
        val releaseIds = mutableListOf<String>()
        val finishedBursts = mutableListOf<Pair<String, Long>>()
        val audioMessages = Collections.synchronizedList(mutableListOf<ByteArray>())
        val transportEvents = Collections.synchronizedList(mutableListOf<String>())
        override fun connect(address: String, channel: String, listener: ConnectionListener) {
            this.address = address
            this.channel = channel
            connectCount++
        }
        override fun requestPtt(requestId: String): Boolean {
            requestCount++
            requestIds += requestId
            pttEvents += "request"
            requestEntered?.countDown()
            allowRequest?.let { assertTrue(it.await(2, TimeUnit.SECONDS)) }
            return true
        }
        override fun releasePtt(requestId: String): Boolean {
            releaseCount++
            releaseIds += requestId
            pttEvents += "release"
            return true
        }
        override fun finishBurst(burstId: String, finalNextSequence: Long): Boolean {
            finishedBursts += burstId to finalNextSequence
            pttEvents += "finish"
            transportEvents += "finish"
            return acceptFinish
        }
        override fun sendAudio(message: ByteArray): Boolean {
            audioMessages += message.copyOf()
            transportEvents += "audio"
            return true
        }
        override fun disconnect() { disconnectCount++ }
    }
}

private const val OLD_BURST = "11111111-1111-4111-8111-111111111111"
private const val NEW_BURST = "22222222-2222-4222-8222-222222222222"

private fun testSnapshot(
    channel: String,
    participants: Int,
    generation: Int = 1,
    incarnation: String = "incarnation",
    floor: FloorSnapshot? = null,
    horizon: Int = 5_000,
) = ControlEvent.Snapshot(
    testSnapshot(
        channel, "member", "token", generation, incarnation, 0, participants,
        0, 0, testPolicy(horizon), floor,
    ),
)

