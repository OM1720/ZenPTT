// Checks real playback ordering, decoder resets, gap PCM, queue draining, and track reuse.
// Verifies retained playback across reconnect using the pipeline's playback observations.
package app.zenptt

import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import android.os.SystemClock
import android.media.AudioManager
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.CopyOnWriteArrayList
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import org.junit.Assert.assertArrayEquals
import kotlin.math.PI
import kotlin.math.sin
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.json.JSONObject
import org.json.JSONArray

@RunWith(AndroidJUnit4::class)
class PlaybackQueueInstrumentationTest {
    @Test
    fun detailedTracePreservesNativePcmOrderAndActualConsumptionOffOn() {
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val writerScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        val traceDirectory = java.nio.file.Files.createTempDirectory(context.cacheDir.toPath(), "playback-trace-").toFile()
        val controller = DetailedTraceController(traceDirectory, writerScope)
        val source = ProtocolV5CaptureTailScenario.markedSignal(16_000)
        val packets = TestAudioSignal.encode(source)
        val rounds = JSONArray()
        var baseline: List<ByteArray>? = null
        var complete = false
        var primaryFailure: Throwable? = null
        try {
            for (enabled in listOf(false, true)) {
                controller.setEnabled(enabled)
                val pipeline = AudioPipeline(context)
                val observer = ProtocolV5CaptureObserver()
                val observations = CopyOnWriteArrayList<PlaybackObservation>()
                val failures = CopyOnWriteArrayList<String>()
                val consumed = AtomicInteger()
                val session = DetailedTrace.session
                val alias = session?.alias("trace-comparison/$FIRST_BURST")
                val identity = session?.let {
                    JSONObject().put("segment", it.segment).put("process", it.process)
                        .put("version", it.version).put("origin", it.origin)
                }
                var cleanupStarted = false
                var roundFailure: Throwable? = null
                try {
                    pipeline.observePlayback(observations::add)
                    val prepared = CountDownLatch(1)
                    pipeline.observeDiagnostics { message ->
                        if (message.startsWith("playback warmed ready=")) prepared.countDown()
                    }
                    pipeline.setSessionActive(true)
                    pipeline.incomingTransmissionStarted()
                    assertTrue("playback was not prepared before media", prepared.await(8, TimeUnit.SECONDS))
                    assertTrue("PCM was produced before media", observations.isEmpty())
                    val beforeMedia = JSONObject(observer.snapshot()).getJSONArray("events")
                    assertTrue("AudioTrack played before media", (0 until beforeMedia.length()).none {
                        beforeMedia.getJSONObject(it).getString("event") == "playback_track"
                    })
                    val audioManager = context.getSystemService(AudioManager::class.java)
                    audioManager.mode = AudioManager.MODE_NORMAL
                    packets.forEach { packet ->
                        assertTrue(pipeline.play("trace-comparison/$FIRST_BURST", packet,
                            { consumed.incrementAndGet() }, failures::add))
                    }
                    val drained = CountDownLatch(1)
                    pipeline.incomingTransmissionEnded(drained::countDown)
                    assertTrue(drained.await(PLAYBACK_TIMEOUT_MS, TimeUnit.MILLISECONDS))
                    assertEquals(AudioManager.MODE_IN_COMMUNICATION, audioManager.mode)
                    assertTrue(failures.toString(), failures.isEmpty())
                    assertEquals(packets.size, consumed.get())
                    assertEquals(0, pipeline.snapshot().queuedFrames)
                    val pcm = observations.filterIsInstance<PlaybackObservation.Pcm>().map { it.bytes }
                    assertEquals(packets.size, pcm.size)
                    TestAudioSignal.assertMatches(ProtocolV5CaptureTailScenario.markedSignal(48_000), pcm.fold(byteArrayOf()) { all, frame -> all + frame })
                    baseline?.let { reference ->
                        assertEquals(reference.size, pcm.size)
                        reference.indices.forEach { assertArrayEquals(reference[it], pcm[it]) }
                    } ?: run { baseline = pcm }
                    cleanupStarted = true
                    closeAndAwait(pipeline)
                    controller.setEnabled(false)
                    if (enabled) {
                        waitUntil(TRACE_CLOSE_MS) { controller.status().closed }
                        val status = controller.status()
                        assertEquals(null, status.failure)
                        assertEquals(0L, status.lost); assertEquals(0L, status.rejected)
                        assertTrue(java.io.File(traceDirectory, "${status.segment}.closed").isFile)
                    }
                    observer.close()
                    rounds.put(JSONObject().put("enabled", enabled).put("consumed", consumed.get())
                        .put("alias", alias ?: JSONObject.NULL)
                        .put("trace_identity", identity ?: JSONObject.NULL)
                        .put("segment", controller.status().segment ?: JSONObject.NULL)
                        .put("pcm", nativePcm(pcm)).put("trace", JSONObject(observer.snapshot())))
                } catch (error: Throwable) {
                    roundFailure = error
                    throw error
                } finally {
                    try {
                        if (!cleanupStarted) closeAndAwait(pipeline)
                    } catch (cleanup: Throwable) {
                        if (roundFailure != null) roundFailure.addSuppressed(cleanup) else throw cleanup
                    } finally { observer.close() }
                }
            }
            complete = true
        } catch (error: Throwable) {
            primaryFailure = error
            throw error
        } finally {
            controller.setEnabled(false)
            try {
                if (controller.status().segment != null) waitUntil(TRACE_CLOSE_MS) { controller.status().closed }
            } catch (cleanup: Throwable) {
                if (primaryFailure != null) primaryFailure.addSuppressed(cleanup) else throw cleanup
            } finally {
                writerScope.cancel()
                retainNativeAndroid("TRACE", JSONObject().put("case", "detailedTracePreservesNativePcmOrderAndActualConsumptionOffOn")
                    .put("success", complete).put("writer_closed", controller.status().closed)
                    .put("process_id", android.os.Process.myPid()).put("trace_directory", traceDirectory.path)
                    .put("signal_profile", "android-tail-marker-v1")
                    .put("source_pcm_base64", android.util.Base64.encodeToString(source, android.util.Base64.NO_WRAP))
                    .put("source_pcm_sha256", V5CaptureTrace.packetHash(source))
                    .put("rounds", rounds))
            }
        }
    }

    @Test
    fun acceptedPacketCreditWaitsForActualDeviceConsumption() {
        val pipeline = AudioPipeline(InstrumentationRegistry.getInstrumentation().targetContext)
        val ready = CountDownLatch(1)
        val allow = CompletableDeferred<Unit>()
        val consumed = AtomicInteger()
        val failures = CopyOnWriteArrayList<String>()
        val observer = ProtocolV5CaptureObserver()
        var beforeCallbacks = -1
        var beforeQueued = -1
        var success = false
        var cleanupComplete = false
        try {
            pipeline.setSessionActive(true)
            pipeline.setPlaybackStartBarrier { ready.countDown(); allow.await() }
            pipeline.incomingTransmissionStarted()
            val packets = encodeTone(440, 3)
            packets.forEach { packet ->
                assertTrue(pipeline.play("old-incarnation/$FIRST_BURST", packet,
                    { consumed.incrementAndGet() }, failures::add))
            }
            assertTrue(ready.await(5, TimeUnit.SECONDS))
            beforeCallbacks = consumed.get()
            beforeQueued = pipeline.snapshot().queuedFrames
            assertEquals(0, consumed.get())
            assertEquals(3, pipeline.snapshot().queuedFrames)
            val drained = CountDownLatch(1)
            pipeline.incomingTransmissionEnded(drained::countDown)
            allow.complete(Unit)
            assertTrue(drained.await(PLAYBACK_TIMEOUT_MS, TimeUnit.MILLISECONDS))
            assertEquals(3, consumed.get())
            assertTrue(failures.toString(), failures.isEmpty())
            assertEquals(0, pipeline.snapshot().queuedFrames)
            success = true
        } finally {
            allow.complete(Unit)
            try {
                closeAndAwait(pipeline)
                cleanupComplete = true
            } finally {
                observer.close()
                retainNativeAndroid("CREDIT", JSONObject().put("case", "acceptedPacketCreditWaitsForActualDeviceConsumption")
                    .put("callbacks_before", beforeCallbacks).put("queued_before", beforeQueued)
                    .put("callbacks_after", consumed.get()).put("success", success).put("cleanup_complete", cleanupComplete)
                    .put("trace", JSONObject(observer.snapshot())))
            }
        }
    }

    @Test
    fun aStarvedTrackReportsTheInterruptedWriteAndFinalCounter() {
        val pipeline = AudioPipeline(InstrumentationRegistry.getInstrumentation().targetContext)
        val observer = AndroidPresentationObserver(pipeline, custodyTrial = false, measurePresentation = false)
        val reports = CopyOnWriteArrayList<Map<String, Any>>()
        val prefix = 12
        val submitted = CountDownLatch(prefix)
        pipeline.observePlayback { if (it is PlaybackObservation.Pcm) submitted.countDown() }
        pipeline.onDiagnostic = { event, values ->
            if (event == "device_changed" && values["reason"] == "playback" && "count" in values) {
                reports.add(values)
            }
        }
        try {
            pipeline.setSessionActive(true)
            pipeline.incomingTransmissionStarted()
            val packets = encodeTone(440, 24)
            packets.take(prefix).forEach { assertTrue(pipeline.play(FIRST_BURST, it)) }
            assertTrue(submitted.await(5, TimeUnit.SECONDS))
            val prefixSamples = prefix.toLong() * AudioConstants.PLAYBACK_SAMPLES_PER_FRAME
            waitUntil { (observer.underrunsAfterConsuming(prefixSamples) ?: 0) > 0 }
            packets.drop(prefix).forEach { assertTrue(pipeline.play(FIRST_BURST, it)) }
            val drained = CountDownLatch(1)
            pipeline.incomingTransmissionEnded(drained::countDown)
            assertTrue(drained.await(PLAYBACK_TIMEOUT_MS, TimeUnit.MILLISECONDS))
            val gap = reports.single { it["frames"] == prefix.toLong() }
            assertTrue(gap["queueFrames"] is Int)
            assertTrue((gap["count"] as Int) > 0)
            val final = reports.single { it["state"] == "ending" }
            assertEquals(packets.size.toLong(), final["frames"])
            assertTrue((final["count"] as Int) >= (gap["count"] as Int))
            assertFalse(observer.trackActive())
        } finally {
            closeAndAwait(pipeline)
        }
    }

    @Test
    fun longEchoUsesOneTrackAndDrainsQueue() {
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val pipeline = AudioPipeline(context)
        val callbackCount = AtomicInteger()
        try {
            pipeline.setSessionActive(true)
            val packet = OpusEncoder().use { encoder ->
                var encoded: ByteArray? = null
                repeat(10) {
                    if (encoded == null) encoded = encoder.encode(sinePcm()).firstOrNull()
                }
                requireNotNull(encoded)
            }
            pipeline.incomingTransmissionStarted()
            repeat(FRAME_COUNT) { pipeline.play("burst", packet) }
            val drained = CountDownLatch(1)
            pipeline.incomingTransmissionEnded {
                callbackCount.incrementAndGet()
                drained.countDown()
            }

            assertTrue(
                "playback drain callback was not called",
                drained.await(PLAYBACK_TIMEOUT_MS, TimeUnit.MILLISECONDS),
            )
            val snapshot = pipeline.snapshot()
            assertEquals(0, snapshot.queuedFrames)
            assertEquals(1, snapshot.playbackGeneration)
            assertEquals(1, snapshot.playbackStarts)
            assertEquals(1, snapshot.playbackStops)
            assertEquals("end", snapshot.playbackStopReason)
            assertEquals(1, callbackCount.get())
        } finally {
            val closed = CountDownLatch(1)
            pipeline.close(closed::countDown)
            assertTrue(
                "audio pipeline did not close",
                closed.await(CLOSE_TIMEOUT_SECONDS, TimeUnit.SECONDS),
            )
        }
        assertEquals(1, callbackCount.get())
    }

    @Test
    fun invalidOpusFrameReturnsOnlyItsOwnQueueSlot() {
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val pipeline = AudioPipeline(context)
        val settled = CountDownLatch(3)
        val consumed = CopyOnWriteArrayList<Int>()
        val lost = CopyOnWriteArrayList<Pair<Int, String>>()
        try {
            pipeline.setSessionActive(true)
            pipeline.incomingTransmissionStarted()
            val packets = encodeTone(440, 2)
            listOf(packets.first(), byteArrayOf(0), packets.last()).forEachIndexed { index, packet ->
                assertTrue(pipeline.play("burst", packet, {
                    consumed.add(index)
                    settled.countDown()
                }, { cause ->
                    lost.add(index to cause)
                    settled.countDown()
                }))
            }
            val drained = CountDownLatch(1)
            pipeline.incomingTransmissionEnded(drained::countDown)
            assertTrue(settled.await(PLAYBACK_TIMEOUT_MS, TimeUnit.MILLISECONDS))
            assertTrue(drained.await(PLAYBACK_TIMEOUT_MS, TimeUnit.MILLISECONDS))
            assertEquals(listOf(0, 2), consumed.toList())
            assertEquals(listOf(1 to "decode_failure"), lost.toList())
            assertEquals(0, pipeline.snapshot().queuedFrames)
        } finally {
            pipeline.close()
        }
    }

    @Test
    fun queuedIndependentBurstsUseFreshDecoderWithoutRestartingTrack() {
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val pipeline = AudioPipeline(context)
        val observations = CopyOnWriteArrayList<PlaybackObservation>()
        val playbackReached = CountDownLatch(1)
        val allowPlayback = CompletableDeferred<Unit>()
        try {
            pipeline.setSessionActive(true)
            pipeline.observePlayback(observations::add)
            pipeline.setPlaybackStartBarrier {
                playbackReached.countDown()
                allowPlayback.await()
            }
            val firstPackets = encodeTone(440, 2)
            val secondPackets = encodeTone(880, 2)
            val expectedFirst = OpusDecoder().use { decoder -> firstPackets.flatMap(decoder::decode) }
            val expectedSecond = OpusDecoder().use { decoder -> secondPackets.flatMap(decoder::decode) }
            pipeline.incomingTransmissionStarted()
            assertTrue(pipeline.play("first", firstPackets.first()))
            assertTrue(playbackReached.await(5, TimeUnit.SECONDS))
            assertTrue(pipeline.play("first", firstPackets.last()))
            secondPackets.forEach { assertTrue(pipeline.play("second", it)) }
            assertEquals(4, pipeline.snapshot().queuedFrames)
            assertTrue(observations.isEmpty())
            val drained = CountDownLatch(1)
            pipeline.incomingTransmissionEnded(drained::countDown)
            allowPlayback.complete(Unit)

            assertTrue(
                "playback drain callback was not called",
                drained.await(PLAYBACK_TIMEOUT_MS, TimeUnit.MILLISECONDS),
            )
            val snapshot = pipeline.snapshot()
            val pcm = observations.filterIsInstance<PlaybackObservation.Pcm>()
            assertEquals(1, snapshot.playbackStarts)
            assertEquals(1, snapshot.playbackStops)
            assertEquals(1, snapshot.playbackGeneration)
            assertEquals(
                listOf("first", "first", "second", "second"),
                pcm.map(PlaybackObservation.Pcm::burstId),
            )
            expectedFirst.zip(pcm.take(2)).forEach { (expected, actual) ->
                assertArrayEquals(expected, actual.bytes)
            }
            expectedSecond.zip(pcm.drop(2)).forEach { (expected, actual) ->
                assertArrayEquals(expected, actual.bytes)
            }
            assertEquals(
                listOf(
                    PlaybackObservation.Pcm("first", expectedFirst[0]),
                    PlaybackObservation.Pcm("first", expectedFirst[1]),
                    PlaybackObservation.DecoderReset("second"),
                    PlaybackObservation.Pcm("second", expectedSecond[0]),
                    PlaybackObservation.Pcm("second", expectedSecond[1]),
                ).map(::observationKey),
                observations.map(::observationKey),
            )
        } finally {
            allowPlayback.complete(Unit)
            pipeline.setPlaybackStartBarrier(null)
            val closed = CountDownLatch(1)
            pipeline.close(closed::countDown)
            assertTrue(
                "audio pipeline did not close",
                closed.await(CLOSE_TIMEOUT_SECONDS, TimeUnit.SECONDS),
            )
        }
    }

    @Test
    fun continuedBurstKeepsDecoderStateWhenMoreFramesArriveDuringPlayback() {
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val pipeline = AudioPipeline(context)
        val observations = CopyOnWriteArrayList<PlaybackObservation>()
        val firstPcmObserved = CountDownLatch(1)
        val allowPlayback = CountDownLatch(1)
        val held = AtomicBoolean()
        try {
            pipeline.setSessionActive(true)
            val packets = encodeTone(440, 4)
            val expected = OpusDecoder().use { decoder -> packets.flatMap(decoder::decode) }
            pipeline.observePlayback { observation ->
                observations += observation
                if (observation is PlaybackObservation.Pcm && held.compareAndSet(false, true)) {
                    firstPcmObserved.countDown()
                    assertTrue(allowPlayback.await(5, TimeUnit.SECONDS))
                }
            }
            pipeline.incomingTransmissionStarted()
            assertTrue(pipeline.play("one", packets[0]))
            assertTrue(firstPcmObserved.await(5, TimeUnit.SECONDS))
            packets.drop(1).forEach { assertTrue(pipeline.play("one", it)) }
            val drained = CountDownLatch(1)
            pipeline.incomingTransmissionEnded(drained::countDown)
            allowPlayback.countDown()

            assertTrue(drained.await(PLAYBACK_TIMEOUT_MS, TimeUnit.MILLISECONDS))
            val pcm = observations.filterIsInstance<PlaybackObservation.Pcm>()
            assertEquals(expected.size, pcm.size)
            expected.indices.forEach { index -> assertArrayEquals(expected[index], pcm[index].bytes) }
            assertTrue(observations.none { it is PlaybackObservation.DecoderReset })
            assertEquals(listOf("one", "one", "one", "one"), pcm.map { it.burstId })
            assertEquals(1, pipeline.snapshot().playbackStarts)
            assertEquals(1, pipeline.snapshot().playbackGeneration)
        } finally {
            allowPlayback.countDown()
            pipeline.observePlayback(null)
            closeAndAwait(pipeline)
        }
    }

    @Test
    fun leadingLossAndLongLossProduceExactPcmAtConsumptionBoundaries() {
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val pipeline = AudioPipeline(context)
        val observations = CopyOnWriteArrayList<PlaybackObservation>()
        try {
            pipeline.setSessionActive(true)
            pipeline.observePlayback(observations::add)
            val firstPacket = encodeTone(440, 1).single()
            val secondPackets = encodeTone(880, 2)
            val expectedFirst = OpusDecoder().use { it.decode(firstPacket).single() }
            val expectedSecond = OpusDecoder().use { decoder ->
                decoder.decodeLoss(2) + decoder.decode(secondPackets[0])
            }
            val expectedAfterLongLoss = OpusDecoder().use { it.decode(secondPackets[1]).single() }
            pipeline.incomingTransmissionStarted()
            assertTrue(pipeline.play("first", firstPacket))
            assertTrue(pipeline.playLoss("second", 2))
            assertTrue(pipeline.play("second", secondPackets[0]))
            assertTrue(pipeline.playLoss("second", 2))
            assertTrue(pipeline.playLoss("second", 2))
            assertTrue(pipeline.playLoss("second", 1))
            assertTrue(pipeline.play("second", secondPackets[1]))
            val drained = CountDownLatch(1)
            pipeline.incomingTransmissionEnded(drained::countDown)

            assertTrue(drained.await(PLAYBACK_TIMEOUT_MS, TimeUnit.MILLISECONDS))
            assertEquals(
                listOf(
                    "pcm" to "first",
                    "reset" to "second",
                    "pcm" to "second",
                    "pcm" to "second",
                    "pcm" to "second",
                    "reset" to "second",
                    "pcm" to "second",
                    "pcm" to "second",
                ),
                observations.map(::observationKey),
            )
            val pcm = observations.filterIsInstance<PlaybackObservation.Pcm>()
            val expected = listOf(expectedFirst) + expectedSecond +
                listOf(staticGapPcmForTest(), expectedAfterLongLoss)
            assertEquals(expected.size, pcm.size)
            expected.indices.forEach { index -> assertArrayEquals(expected[index], pcm[index].bytes) }
            assertEquals(1, pipeline.snapshot().playbackStarts)
        } finally {
            pipeline.observePlayback(null)
            val closed = CountDownLatch(1)
            pipeline.close(closed::countDown)
            assertTrue(closed.await(CLOSE_TIMEOUT_SECONDS, TimeUnit.SECONDS))
        }
    }

    @Test
    fun reconnectRetainsQueuedPcmDecoderTrackAndGeneration() {
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val pipeline = AudioPipeline(context)
        val connection = InstrumentationConnection()
        var nowMs = 0L
        val viewModel = ChannelViewModel(
            InstrumentationStore(),
            connection,
            audio = pipeline,
            diagnostics = Diagnostics { nowMs },
            nowMs = { nowMs },
        )
        val observations = CopyOnWriteArrayList<PlaybackObservation>()
        val firstPcmObserved = CountDownLatch(1)
        val allowPlayback = CountDownLatch(1)
        val held = AtomicBoolean()
        val nativeObserver = ProtocolV5CaptureObserver()
        try {
            pipeline.observePlayback { observation ->
                observations += observation
                if (observation is PlaybackObservation.Pcm && held.compareAndSet(false, true)) {
                    firstPcmObserved.countDown()
                    assertTrue(allowPlayback.await(5, TimeUnit.SECONDS))
                }
            }
            val packets = encodeTone(440, 6)
            val expected = OpusDecoder().use { decoder -> packets.flatMap(decoder::decode) }
            viewModel.setChannelCode("ROOM1")
            viewModel.connect()
            viewModel.onControl(instrumentationSnapshot(generation = 1))
            viewModel.onControl(ControlEvent.BurstStarted(FIRST_BURST, 0))
            viewModel.onAudio(downlink(FIRST_BURST, 0, packets.take(5)))
            assertTrue(firstPcmObserved.await(5, TimeUnit.SECONDS))
            waitUntil { pipeline.snapshot().queuedFrames == 5 }

            nowMs = 500
            viewModel.onReconnecting(1)
            viewModel.onControl(instrumentationSnapshot(generation = 2, nextBurstIndex = 1))
            viewModel.onAudio(downlink(FIRST_BURST, 0, packets))
            viewModel.onControl(testSealed(FIRST_BURST, 0, 6, "complete"))
            allowPlayback.countDown()

            waitUntil(PLAYBACK_TIMEOUT_MS) {
                pipeline.snapshot().queuedFrames == 0 && pipeline.snapshot().playbackStops == 1
            }
            val pcm = observations.filterIsInstance<PlaybackObservation.Pcm>()
            assertEquals(expected.size, pcm.size)
            expected.indices.forEach { index -> assertArrayEquals(expected[index], pcm[index].bytes) }
            assertEquals(List(6) { FIRST_BURST }, pcm.map { it.burstId })
            assertTrue(observations.none { it is PlaybackObservation.DecoderReset })
            assertEquals(1, pipeline.snapshot().playbackStarts)
            assertEquals(1, pipeline.snapshot().playbackStops)
            assertEquals(1, pipeline.snapshot().playbackGeneration)
            assertEquals(1, connection.connectCount)
            nativeObserver.close()
            retainNativeAndroid("RECONNECT", JSONObject().put("case", "reconnectRetainsQueuedPcmDecoderTrackAndGeneration")
                .put("fresh", nativePcm(expected)).put("actual", nativePcm(pcm.map { it.bytes }))
                .put("decoder_resets", observations.filterIsInstance<PlaybackObservation.DecoderReset>().size)
                .put("starts", pipeline.snapshot().playbackStarts).put("stops", pipeline.snapshot().playbackStops)
                .put("generation", pipeline.snapshot().playbackGeneration).put("connections", connection.connectCount)
                .put("trace", JSONObject(nativeObserver.snapshot())))
        } finally {
            allowPlayback.countDown()
            pipeline.observePlayback(null)
            viewModel.close()
            try { runBlocking { pipeline.awaitCleanup() } } finally { nativeObserver.close() }
        }
    }

    @Test
    fun emptyBurstBetweenNonemptyBurstsDoesNotCreatePlaybackEvents() {
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val pipeline = AudioPipeline(context)
        val viewModel = ChannelViewModel(
            InstrumentationStore(),
            InstrumentationConnection(),
            audio = pipeline,
            diagnostics = Diagnostics { 0 },
            nowMs = { 0 },
        )
        val observations = CopyOnWriteArrayList<PlaybackObservation>()
        val playbackReached = CountDownLatch(1)
        val allowPlayback = CompletableDeferred<Unit>()
        try {
            pipeline.observePlayback(observations::add)
            val prepared = CountDownLatch(1)
            val released = CountDownLatch(1)
            val emptyDrained = CountDownLatch(1)
            val messages = CopyOnWriteArrayList<String>()
            pipeline.observeDiagnostics { message ->
                messages.add(message)
                if (message.startsWith("playback warmed ready=")) prepared.countDown()
            }
            pipeline.observeLifecycle {
                if (it == AudioLifecycleObservation.PlaybackReleased) released.countDown()
            }
            pipeline.setSessionActive(true)
            pipeline.incomingTransmissionStarted()
            assertTrue("empty announcement did not warm its route", prepared.await(8, TimeUnit.SECONDS))
            pipeline.incomingTransmissionEnded(emptyDrained::countDown)
            assertTrue("empty announcement did not drain", emptyDrained.await(5, TimeUnit.SECONDS))
            assertEquals("empty announcement created an AudioTrack", 1L, released.count)
            runBlocking { pipeline.awaitCleanup() }
            assertTrue("empty announcement produced PCM", observations.isEmpty())
            assertTrue("empty announcement played its track", messages.none { it.startsWith("playback started ") })
            assertEquals(0, pipeline.snapshot().playbackStarts)
            assertEquals(0, pipeline.playbackQueuedFrames())
            pipeline.observeDiagnostics(null)
            pipeline.observeLifecycle(null)
            pipeline.setPlaybackStartBarrier {
                playbackReached.countDown()
                allowPlayback.await()
            }
            val firstPackets = encodeTone(440, 5)
            val thirdPackets = encodeTone(880, 2)
            val expectedFirst = OpusDecoder().use { it.decodeAll(firstPackets) }
            val expectedThird = OpusDecoder().use { it.decodeAll(thirdPackets) }
            viewModel.setChannelCode("ROOM1")
            viewModel.connect()
            viewModel.onControl(instrumentationSnapshot())
            viewModel.onControl(ControlEvent.BurstStarted(FIRST_BURST, 0))
            viewModel.onAudio(downlink(FIRST_BURST, 0, firstPackets))
            viewModel.onControl(testSealed(FIRST_BURST, 0, 5, "complete"))
            assertTrue(playbackReached.await(5, TimeUnit.SECONDS))
            waitUntil { pipeline.snapshot().queuedFrames == 5 }
            viewModel.onControl(ControlEvent.BurstStarted(EMPTY_BURST, 1))
            viewModel.onControl(testSealed(EMPTY_BURST, 1, 0, "complete"))
            viewModel.onControl(ControlEvent.BurstStarted(THIRD_BURST, 2))
            viewModel.onAudio(downlink(THIRD_BURST, 0, thirdPackets))
            viewModel.onControl(testSealed(THIRD_BURST, 2, 2, "complete"))
            assertTrue(observations.isEmpty())
            allowPlayback.complete(Unit)

            waitUntil(PLAYBACK_TIMEOUT_MS) {
                pipeline.snapshot().queuedFrames == 0 && pipeline.snapshot().playbackStops == 1
            }
            val pcm = observations.filterIsInstance<PlaybackObservation.Pcm>()
            val expected = expectedFirst + expectedThird
            assertEquals(expected.size, pcm.size)
            expected.indices.forEach { index -> assertArrayEquals(expected[index], pcm[index].bytes) }
            assertEquals(
                List(5) { FIRST_BURST } + List(2) { THIRD_BURST },
                pcm.map { it.burstId },
            )
            assertTrue(observations.none {
                it is PlaybackObservation.Pcm && it.burstId == EMPTY_BURST
            })
            assertEquals(listOf(THIRD_BURST), observations.filterIsInstance<PlaybackObservation.DecoderReset>().map { it.burstId })
            assertEquals(1, pipeline.snapshot().playbackStarts)
            assertEquals(2, pipeline.snapshot().playbackGeneration)
        } finally {
            allowPlayback.complete(Unit)
            pipeline.setPlaybackStartBarrier(null)
            pipeline.observePlayback(null)
            viewModel.close()
            runBlocking { pipeline.awaitCleanup() }
        }
    }

    private fun closeAndAwait(pipeline: AudioPipeline) {
        val closed = CountDownLatch(1)
        pipeline.close(closed::countDown)
        assertTrue(closed.await(CLOSE_TIMEOUT_SECONDS, TimeUnit.SECONDS))
        runBlocking { pipeline.awaitCleanup() }
    }

    private fun staticGapPcmForTest(): ByteArray {
        val pcm = ByteArray(AudioConstants.PLAYBACK_PCM_BYTES_PER_FRAME * 4)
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

    private fun sinePcm(): ByteArray {
        val buffer = ByteBuffer.allocate(AudioConstants.PCM_BYTES_PER_FRAME)
            .order(ByteOrder.LITTLE_ENDIAN)
        repeat(AudioConstants.SAMPLES_PER_FRAME) { index ->
            val sample = (sin(2 * PI * 440 * index / AudioConstants.SAMPLE_RATE) * 10_000).toInt()
            buffer.putShort(sample.toShort())
        }
        return buffer.array()
    }

    private fun encodeTone(frequency: Int, frameCount: Int): List<ByteArray> {
        val buffer = ByteBuffer.allocate(AudioConstants.PCM_BYTES_PER_FRAME)
            .order(ByteOrder.LITTLE_ENDIAN)
        repeat(AudioConstants.SAMPLES_PER_FRAME) { index ->
            val sample = (sin(2 * PI * frequency * index / AudioConstants.SAMPLE_RATE) * 10_000).toInt()
            buffer.putShort(sample.toShort())
        }
        return OpusEncoder().use { encoder ->
            List(frameCount) { encoder.encode(buffer.array()).single() }
        }
    }

    private fun OpusDecoder.decodeAll(packets: List<ByteArray>): List<ByteArray> =
        packets.flatMap(::decode)

    private fun downlink(burstId: String, sequence: Long, packets: List<ByteArray>): ByteArray =
        AudioFrameCodec.encode(
            testEnvelope(MediaDirection.Downlink, burstId, sequence, packets),
        )

    private fun instrumentationSnapshot(
        generation: Int = 1,
        nextBurstIndex: Long = 0,
    ) = ControlEvent.Snapshot(
        testSnapshot(
            channel = "ROOM1",
            memberId = "member",
            resumeToken = "token",
            generation = generation,
            channelIncarnationId = "incarnation",
            revision = 0,
            participantCount = 2,
            eligibleFromIndex = 0,
            nextBurstIndex = nextBurstIndex,
            audioPolicy = AudioPolicy.Default,
            floor = null,
        ),
    )

    private fun waitUntil(timeoutMs: Long = 5_000, condition: () -> Boolean) {
        val deadline = SystemClock.elapsedRealtime() + timeoutMs
        while (!condition() && SystemClock.elapsedRealtime() < deadline) Thread.sleep(10)
        assertTrue(condition())
    }

    private class InstrumentationStore : ConnectionPreferences {
        override fun load() = DEFAULT_SERVER_ADDRESS
        override fun save(value: String) = Unit
    }

    private class InstrumentationConnection : ConnectionClient {
        var connectCount = 0
        override fun connect(address: String, channel: String, listener: ConnectionListener) {
            connectCount += 1
        }
        override fun listen(burstIndex: Long, nextSequence: Long) = true
        override fun sendAudio(message: ByteArray) = true
        override fun disconnect() = Unit
    }

    private fun observationKey(observation: PlaybackObservation): Pair<String, String> =
        when (observation) {
            is PlaybackObservation.DecoderReset -> "reset" to observation.burstId
            is PlaybackObservation.Pcm -> "pcm" to observation.burstId
        }

    private companion object {
        const val FIRST_BURST = "11111111-1111-4111-8111-111111111111"
        const val EMPTY_BURST = "22222222-2222-4222-8222-222222222222"
        const val THIRD_BURST = "33333333-3333-4333-8333-333333333333"
        const val FRAME_COUNT = 121
        const val PLAYBACK_TIMEOUT_MS = 30_000L
        const val CLOSE_TIMEOUT_SECONDS = 8L
    }
}
