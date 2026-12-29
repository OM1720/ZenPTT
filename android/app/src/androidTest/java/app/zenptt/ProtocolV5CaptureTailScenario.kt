package app.zenptt

import android.Manifest
import android.os.ParcelFileDescriptor
import android.util.Base64
import androidx.test.platform.app.InstrumentationRegistry
import androidx.test.ext.junit.runners.AndroidJUnit4
import android.os.SystemClock
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.async
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.withTimeout
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference
import java.util.UUID
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.math.PI
import kotlin.math.sin

@RunWith(AndroidJUnit4::class)
class NativeCaptureTailTest {
    @Test
    fun inFlightFrameReachesIndependentPeerAndNativePlayback() {
        runBlocking { ProtocolV5CaptureTailScenario.run() }
    }
}

internal object ProtocolV5CaptureTailScenario {
    suspend fun run() = coroutineScope {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        val properties = ParcelFileDescriptor.AutoCloseInputStream(
            instrumentation.uiAutomation.executeShellCommand("getprop"),
        ).bufferedReader().use { it.readText() }
        check(properties.lineSequence().any { it == "[ro.kernel.qemu]: [1]" }) {
            "Native tail scenario requires the selected emulator"
        }
        val context = instrumentation.targetContext
        instrumentation.uiAutomation.grantRuntimePermission(context.packageName, Manifest.permission.RECORD_AUDIO)
        val pipeline = AudioPipeline(context)
        pipeline.setHeadsetEnabled(false)
        val source = markedSignal(16_000)
        val frames = AtomicInteger()
        val tailEntered = CountDownLatch(1)
        val releaseTail = CountDownLatch(1)
        val played = CopyOnWriteArrayList<PlaybackObservation>()
        val drains = CopyOnWriteArrayList<String>()
        val wire = AndroidPublicSocketObserver()
        val transport = ZenWebSocketClient().also(wire::install)
        val connection = RecordedConnection(transport)
        val preferences = object : ConnectionPreferences {
            private var address = ""
            override fun load() = address
            override fun save(value: String) { address = value }
        }
        val closed = CountDownLatch(1)
        val viewModel = ChannelViewModel(preferences, connection, pipeline,
            healthClient = OkHttpServerHealthClient(), onClosed = closed::countDown)
        val observer = ProtocolV5CaptureObserver()
        val room = "TAIL." + UUID.randomUUID().toString().replace("-", "").uppercase()
        val meter = CaptureTailMeter(this, testServerAddress(), room)
        val responseMeter = async { meter.replay() }
        var burst = ""
        var success = false
        var cleanupComplete = false
        var rendered = byteArrayOf()
        var primaryFailure: Throwable? = null
        var cleanupFailure: Throwable? = null
        pipeline.observePlayback(played::add)
        pipeline.observeDiagnostics { message ->
            if (message.startsWith("playback drain ")) drains.add(message)
        }
        pipeline.beforeCaptureEncode { pcm ->
            val frame = frames.getAndIncrement()
            check(frame < TestAudioSignal.FRAMES) { "Unexpected frame after controlled tail" }
            source.copyInto(pcm, 0, frame * pcm.size, (frame + 1) * pcm.size)
            if (frame == TestAudioSignal.FRAMES - 1) {
                tailEntered.countDown()
                check(releaseTail.await(5, TimeUnit.SECONDS)) { "Tail barrier was not released" }
            }
        }
        try {
            viewModel.setServerAddress(testServerAddress())
            viewModel.setChannelCode(room)
            withTimeout(15_000) { meter.ready.await() }
            viewModel.connect()
            withTimeout(10_000) { viewModel.state.first { it.status == SessionStatus.Ready } }
            viewModel.pttDown()
            withTimeout(10_000) { viewModel.state.first { it.status == SessionStatus.Transmitting } }
            withTimeout(8_000) { while (tailEntered.count != 0L) delay(5) }
            burst = connection.controls.filterIsInstance<ControlEvent.PttGranted>().single().burstId
            // Stop records the coordinator request synchronously. The native frame
            // already entered encoding and must enqueue before stop completion/F.
            viewModel.pttUp()
            releaseTail.countDown()
            withTimeout(15_000) {
                while (connection.controls.filterIsInstance<ControlEvent.PttEnded>().none {
                        it.burstId == burst && it.state == "sealed"
                    } || played.filterIsInstance<PlaybackObservation.Pcm>().size < TestAudioSignal.FRAMES ||
                    viewModel.state.value.status != SessionStatus.Ready ||
                    drains.none { it.contains("completed=true") }) delay(10)
            }
            val terminal = connection.controls.filterIsInstance<ControlEvent.PttEnded>().last { it.burstId == burst }
            assertEquals(TestAudioSignal.FRAMES.toLong(), terminal.finalNextSequence)
            assertEquals(TestAudioSignal.FRAMES, frames.get())
            val pcm = played.filterIsInstance<PlaybackObservation.Pcm>()
            assertEquals(TestAudioSignal.FRAMES, pcm.size)
            assertEquals(1, pcm.map { it.burstId }.distinct().size)
            val responseId = pcm.first().burstId.substringAfterLast('/')
            assertTrue(responseId != burst)
            assertEquals(responseId, responseMeter.await())
            val response = connection.controls.filterIsInstance<ControlEvent.BurstSealed>()
                .single { it.burstId == responseId }
            assertEquals("complete", response.result)
            assertEquals(TestAudioSignal.FRAMES.toLong(), response.finalNextSequence)
            rendered = pcm.fold(byteArrayOf()) { all, frame -> all + frame.bytes }
            TestAudioSignal.assertMatches(markedSignal(48_000), rendered)
            assertTrue("Missing successful native AudioTrack drain",
                drains.any { it.contains("completed=true") })
            assertEquals(0, pipeline.snapshot().queuedFrames)
            success = true
        } catch (error: Throwable) {
            primaryFailure = error
        } finally {
            val stateBeforeCleanup = nativeCoordinatorState(viewModel)
            releaseTail.countDown()
            responseMeter.cancel()
            meter.close()
            try {
                viewModel.disconnect()
                viewModel.close()
                check(closed.await(8, TimeUnit.SECONDS)) { "Native tail pipeline cleanup did not complete" }
                withTimeout(8_000) { pipeline.awaitCleanup() }
                pipeline.beforeCaptureEncode(null)
                pipeline.observePlayback(null)
                pipeline.observeDiagnostics(null)
                cleanupComplete = true
            } catch (error: Throwable) {
                cleanupFailure = error
            } finally {
                observer.close()
                rendered = played.filterIsInstance<PlaybackObservation.Pcm>()
                    .fold(byteArrayOf()) { all, frame -> all + frame.bytes }
                val report = JSONObject().apply {
                    put("media_protocol", "zenptt.v5")
                    put("case", "NativeCaptureTailTest::inFlightFrameReachesIndependentPeerAndNativePlayback")
                    put("scope", "emulator_native_tail")
                    put("signal_profile", "android-tail-marker-v1")
                    put("getprop", properties)
                    put("audio_source", "synthetic_pcm_after_real_AudioRecord_read")
                    put("burst_id", burst)
                    put("success", success)
                    put("cleanup_complete", cleanupComplete)
                    put("primary_failure", primaryFailure?.javaClass?.simpleName ?: JSONObject.NULL)
                    put("cleanup_failure", cleanupFailure?.javaClass?.simpleName ?: JSONObject.NULL)
                    put("source_pcm_sha256", V5CaptureTrace.packetHash(source))
                    put("source_pcm_base64", Base64.encodeToString(source, Base64.NO_WRAP))
                    put("rendered_pcm_sha256", V5CaptureTrace.packetHash(rendered))
                    put("rendered_pcm_base64", Base64.encodeToString(rendered, Base64.NO_WRAP))
                    put("rendered_pcm_bytes", rendered.size)
                    put("drain_records", JSONArray(drains))
                    put("state", stateBeforeCleanup)
                    put("wire", wire.snapshot())
                    put("trace", JSONObject(observer.snapshot()))
                }
                runCatching { retainNativeAndroid("TAIL", report) }.onFailure { retention ->
                    val original = primaryFailure ?: cleanupFailure
                    if (original != null) original.addSuppressed(retention) else throw retention
                }
            }
        }
        primaryFailure?.let { failure ->
            cleanupFailure?.let(failure::addSuppressed)
            throw failure
        }
        cleanupFailure?.let { throw it }
    }

    // Distinct final-frame frequencies make a repeated predecessor detectable.
    // The independent offline assessor defines its own reference and verdict.
    fun markedSignal(rate: Int): ByteArray {
        val pcm = TestAudioSignal.pcm(rate)
        val frequencies = intArrayOf(1300, 1700, 2300, 3100, 1900)
        val frameSamples = rate / 50
        ByteBuffer.wrap(pcm).order(ByteOrder.LITTLE_ENDIAN).apply {
            position((TestAudioSignal.FRAMES - frequencies.size) * frameSamples * 2)
            frequencies.forEach { frequency ->
                repeat(frameSamples) { sample ->
                    putShort((9000 * sin(2 * PI * frequency * sample / rate)).toInt().toShort())
                }
            }
        }
        return pcm
    }
}

// A protocol fixture relays the original encoded packets with a fresh grant.
// It has no Android client, codec, coordinator or playback dependency.
private class CaptureTailMeter(scope: CoroutineScope, address: String, private val room: String) : AutoCloseable {
    private val controls = Channel<Any>(Channel.UNLIMITED)
    private val pongs = Channel<JSONObject>(1)
    private val http = OkHttpClient()
    private val clockSample = AtomicReference<JSONObject>()
    val ready = kotlinx.coroutines.CompletableDeferred<Unit>()
    private val socket = http.newWebSocket(Request.Builder().url(address.trimEnd('/') + "/ws")
        .header("Sec-WebSocket-Protocol", "zenptt.v5").build(), object : WebSocketListener() {
        override fun onOpen(webSocket: WebSocket, response: Response) {
            check(webSocket.send(JSONObject().put("type", "join").put("channel", room).toString()))
        }
        override fun onMessage(webSocket: WebSocket, text: String) {
            val row = JSONObject(text)
            if (row.getString("type") == "pong") pongs.trySend(row) else controls.trySend(row)
        }
        override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
            controls.trySend(bytes)
        }
        override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
            controls.close(t)
            pongs.close(t)
        }
    })
    private val heartbeat = scope.launch {
        val snapshot = control("snapshot")
        val policy = snapshot.getJSONObject("audio_policy")
        val window = policy.getLong("resume_window_ms")
        send(JSONObject().put("type", "listen").put("burst_index", snapshot.getLong("eligible_from_index"))
            .put("next_sequence", 0))
        var id = 0L
        while (true) {
            id++
            val sent = SystemClock.elapsedRealtime()
            send(JSONObject().put("type", "ping").put("id", id).put("client_send_ms", sent))
            val pong = pongs.receive()
            check(pong.getLong("id") == id && pong.getLong("client_send_ms") == sent)
            clockSample.set(JSONObject().put("id", id).put("client_receive_ms", SystemClock.elapsedRealtime()))
            ready.complete(Unit)
            delay((window + 5) / 6)
        }
    }

    private fun send(value: JSONObject) = check(socket.send(value.toString()))

    private suspend fun control(type: String): JSONObject = withTimeout(15_000) {
        var row: JSONObject?
        do { row = controls.receive() as? JSONObject } while (row?.optString("type") != type)
        requireNotNull(row)
    }

    suspend fun replay(): String = withTimeout(25_000) {
        ready.await()
        val packets = mutableListOf<ByteArray>()
        while (true) {
            when (val row = controls.receive()) {
                is JSONObject -> if (row.optString("type") == "burst_sealed") {
                    check(row.getString("result") == "complete" &&
                        row.getInt("final_next_sequence") == TestAudioSignal.FRAMES)
                    break
                }
                is ByteString -> {
                    val data = ByteBuffer.wrap(row.toByteArray())
                    check(data.get().toInt() == 5 && data.get().toInt() == 2)
                    data.position(18)
                    check(data.int == packets.size)
                    repeat(data.short.toInt() and 0xffff) {
                        data.long
                        val packet = ByteArray(data.short.toInt() and 0xffff)
                        data.get(packet)
                        packets.add(packet)
                    }
                    check(!data.hasRemaining())
                }
            }
        }
        check(packets.size == TestAudioSignal.FRAMES)
        send(JSONObject().put("type", "ptt_request").put("request_seq", 1).put("clock_sample", clockSample.get()))
        val grant = control("ptt_granted")
        val id = UUID.fromString(grant.getString("burst_id"))
        packets.forEachIndexed { sequence, packet ->
            if (sequence > 0) delay(20)
            val timestamp = SystemClock.elapsedRealtime() + grant.getLong("clock_offset_ms")
            val frame = ByteBuffer.allocate(34 + packet.size)
                .put(5.toByte()).put(1.toByte()).putLong(id.mostSignificantBits).putLong(id.leastSignificantBits)
                .putInt(sequence).putShort(1.toShort()).putLong(timestamp).putShort(packet.size.toShort()).put(packet)
            check(socket.send(frame.array().toByteString()))
        }
        send(JSONObject().put("type", "burst_end").put("burst_id", id.toString())
            .put("final_next_sequence", packets.size))
        id.toString()
    }

    override fun close() {
        heartbeat.cancel()
        socket.close(1000, null)
        http.dispatcher.executorService.shutdown()
        http.connectionPool.evictAll()
    }
}
