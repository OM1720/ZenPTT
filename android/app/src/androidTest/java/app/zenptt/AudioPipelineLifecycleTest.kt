// Checks audio route and job lifecycles with real Android audio resources.
// Covers indicator/capture barriers, queued-cue scheduling, and cleanup completion.
package app.zenptt

import android.Manifest
import android.media.AudioFormat
import android.media.AudioTrack
import android.os.Process
import android.os.SystemClock
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.Rule
import org.junit.rules.TestWatcher
import org.junit.runner.Description
import org.junit.runner.RunWith
import java.util.concurrent.CountDownLatch
import java.util.concurrent.FutureTask
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference
import java.util.concurrent.CopyOnWriteArrayList
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.ExecutorCoroutineDispatcher
import java.util.concurrent.ScheduledThreadPoolExecutor

@RunWith(AndroidJUnit4::class)
class AudioPipelineLifecycleTest {
    @Test
    fun rendererFailureAfterQueuedEndReportsFailureOnlyAfterTrackRelease() = assertRendererFailure(false)

    @Test
    fun rendererFailureBeforeEndRetainsFailureAfterWorkerCompletion() = assertRendererFailure(true)

    private fun assertRendererFailure(endAfterFailure: Boolean) {
        val pipeline = observedPipeline(InstrumentationRegistry.getInstrumentation().targetContext)
        val barrier = kotlinx.coroutines.CompletableDeferred<Unit>()
        val released = AtomicBoolean()
        val failedAfterRelease = AtomicBoolean()
        val successes = AtomicInteger()
        val failures = AtomicInteger()
        val losses = AtomicInteger()
        val completed = CountDownLatch(1)
        pipeline.setPlaybackStartBarrier { barrier.await() }
        pipeline.observeLifecycle { if (it == AudioLifecycleObservation.PlaybackReleased) released.set(true) }
        pipeline.observePlayback { if (it is PlaybackObservation.Pcm) error("Injected renderer failure") }
        fun end() = pipeline.incomingTransmissionEnded(
            { successes.incrementAndGet() },
            {
                failedAfterRelease.set(released.get())
                failures.incrementAndGet()
                completed.countDown()
            },
        )
        try {
            val packet = OpusEncoder().use { encoder ->
                (0 until 10).firstNotNullOf { encoder.encode(ByteArray(AudioConstants.PCM_BYTES_PER_FRAME)).firstOrNull() }
            }
            pipeline.incomingTransmissionStarted()
            assertTrue(pipeline.play("failure-burst", packet, {}, { losses.incrementAndGet() }))
            if (!endAfterFailure) end()
            barrier.complete(Unit)
            if (endAfterFailure) {
                runBlocking { kotlinx.coroutines.withTimeout(8_000) { pipeline.awaitCleanup() } }
                assertTrue("renderer did not release its track", released.get())
                end()
            }
            assertTrue("failure callback was not delivered", completed.await(5, TimeUnit.SECONDS))
            assertTrue("failure preceded track release", failedAfterRelease.get())
            assertEquals(0, successes.get())
            assertEquals(1, failures.get())
            assertEquals(1, losses.get())
            assertEquals(0, pipeline.playbackQueuedFrames())
        } finally {
            barrier.complete(Unit)
            closeAndAwait(pipeline)
        }
        assertEquals(1, failures.get())
    }

    @get:Rule
    val cueEvidence = object : TestWatcher() {
        override fun finished(description: Description) {
            // Persist the bounded trace on both success and failure, after cleanup.
            // TestRunner is already retained by the Android evidence collector.
            cueReport().lineSequence().filter(String::isNotEmpty).forEach { event ->
                android.util.Log.i("TestRunner", "cue ${description.methodName}: $event")
            }
        }
    }

    @Test
    fun reportsUserFacingRouteLifecycle() {
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val pipeline = observedPipeline(context)
        val prepared = CountDownLatch(1)
        val released = AtomicBoolean()
        val started = AtomicBoolean()
        pipeline.observeDiagnostics { message ->
            if (message.startsWith("playback warmed ready=")) prepared.countDown()
            if (message.startsWith("playback started ")) started.set(true)
        }
        pipeline.observeLifecycle { if (it == AudioLifecycleObservation.PlaybackReleased) released.set(true) }
        try {
            pipeline.setSessionActive(true)
            assertNotEquals(AudioRouteStatus.Inactive, pipeline.routeStatus.value)
            pipeline.incomingTransmissionStarted()
            assertTrue("announced playback was not prepared", prepared.await(8, TimeUnit.SECONDS))
            pipeline.interruptIncomingPlayback()
            runBlocking { kotlinx.coroutines.withTimeout(5_000) { pipeline.awaitCleanup() } }
            assertFalse("empty announcement created an AudioTrack", released.get())
            assertFalse("cancelled announcement played its track", started.get())
            assertEquals(0, pipeline.playbackQueuedFrames())

            pipeline.setSessionActive(false)
            assertEquals(AudioRouteStatus.Inactive, pipeline.routeStatus.value)

            val warmedAgain = CountDownLatch(1)
            pipeline.observeDiagnostics { message ->
                if (message.startsWith("playback warmed ready=")) warmedAgain.countDown()
            }
            pipeline.setSessionActive(true)
            pipeline.incomingTransmissionStarted()
            assertTrue("second announcement did not warm its route", warmedAgain.await(8, TimeUnit.SECONDS))
            pipeline.setSessionActive(false)
            val packet = OpusEncoder().use { encoder ->
                (0 until 10).firstNotNullOf { encoder.encode(ByteArray(AudioConstants.PCM_BYTES_PER_FRAME)).firstOrNull() }
            }
            val consumed = AtomicInteger()
            val failed = AtomicBoolean()
            val drained = CountDownLatch(1)
            assertTrue(pipeline.play("inactive-tail", packet, { consumed.incrementAndGet() }, { failed.set(true) }))
            pipeline.incomingTransmissionEnded(drained::countDown, { failed.set(true); drained.countDown() })
            assertTrue("inactive cleanup blocked accepted playback", drained.await(5, TimeUnit.SECONDS))
            runBlocking { pipeline.awaitCleanup() }
            assertFalse("inactive accepted tail failed", failed.get())
            assertEquals(1, consumed.get())
            assertTrue("accepted tail completed before AudioTrack release", released.get())
            assertEquals(AudioRouteStatus.Inactive, pipeline.routeStatus.value)
        } finally {
            closeAndAwait(pipeline)
        }
    }
    @Test
    fun stopReturnsImmediatelyAndSignalsOnceAfterCleanup() {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        val context = instrumentation.targetContext
        instrumentation.uiAutomation.grantRuntimePermission(
            context.packageName,
            Manifest.permission.RECORD_AUDIO,
        )
        for (stopDuringWarmup in listOf(true, false)) {
            val pipeline = observedPipeline(context)
            val boundaryEntered = CountDownLatch(1)
            val allowBoundary = CountDownLatch(1)
            val boundaryTimedOut = AtomicBoolean()
            val cueStarted = AtomicBoolean()
            val sentPackets = AtomicInteger()
            val lifecycle = CopyOnWriteArrayList<AudioLifecycleObservation>()
            val callbackSnapshot = AtomicReference<AudioPipelineSnapshot>()
            val callbackLifecycle = AtomicReference<List<AudioLifecycleObservation>>()
            val callbackCount = AtomicInteger()
            pipeline.observeLifecycle(lifecycle::add)
            pipeline.observeDiagnostics { message ->
                if (message.startsWith("grant_tone started")) cueStarted.set(true)
                if (stopDuringWarmup && message.startsWith("capture warmed_up ")) {
                    boundaryEntered.countDown()
                    if (!allowBoundary.await(5, TimeUnit.SECONDS)) boundaryTimedOut.set(true)
                }
            }
            try {
                pipeline.start {
                    sentPackets.incrementAndGet()
                    if (!stopDuringWarmup) {
                        boundaryEntered.countDown()
                        val released = allowBoundary.await(5, TimeUnit.SECONDS)
                        if (!released) boundaryTimedOut.set(true)
                        check(released)
                    }
                    true
                }
                assertFalse("capture started before grant", pipeline.snapshot().capturing)
                pipeline.grantCapture()
                assertTrue("capture stop boundary was not reached", boundaryEntered.await(5, TimeUnit.SECONDS))
                val stopped = CountDownLatch(1)
                val stopCall = FutureTask {
                    pipeline.stop {
                        callbackSnapshot.set(pipeline.snapshot())
                        callbackLifecycle.set(lifecycle.toList())
                        callbackCount.incrementAndGet()
                        stopped.countDown()
                    }
                }
                Thread(stopCall, "audio-test-stop").apply { isDaemon = true; start() }
                stopCall.get(5, TimeUnit.SECONDS)
                assertEquals("cleanup completed while its owner was blocked", 1L, stopped.count)
                allowBoundary.countDown()
                assertTrue("audio stop callback was not called", stopped.await(5, TimeUnit.SECONDS))
                assertFalse("capture stop boundary timed out", boundaryTimedOut.get())
                assertFalse("capture was still active in stop callback", callbackSnapshot.get().capturing)
                assertTrue(
                    "AudioRecord was not released before stop callback",
                    AudioLifecycleObservation.CaptureReleased in callbackLifecycle.get(),
                )
                if (stopDuringWarmup) {
                    assertFalse("cancelled preparation started its grant cue", cueStarted.get())
                    assertEquals("cancelled preparation sent audio", 0, sentPackets.get())
                }
                assertEquals(1, callbackCount.get())
            } finally {
                allowBoundary.countDown()
                pipeline.observeDiagnostics(null)
                pipeline.observeLifecycle(null)
                closeAndAwait(pipeline)
            }
            assertEquals(1, callbackCount.get())
        }
    }

    @Test
    fun playbackAndIndicatorBarriersDelayGrantedCapture() {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        val context = instrumentation.targetContext
        instrumentation.uiAutomation.grantRuntimePermission(
            context.packageName,
            Manifest.permission.RECORD_AUDIO,
        )
        val pipeline = observedPipeline(context)
        val indicatorEnded = CountDownLatch(1)
        val captureActiveAtIndicatorEnd = AtomicBoolean(false)
        try {
            pipeline.setSessionActive(true)
            val packet = OpusEncoder().use { encoder ->
                var encoded: ByteArray? = null
                repeat(10) {
                    if (encoded == null) {
                        encoded = encoder.encode(ByteArray(AudioConstants.PCM_BYTES_PER_FRAME))
                            .firstOrNull()
                    }
                }
                requireNotNull(encoded)
            }
            pipeline.incomingTransmissionStarted()
            repeat(20) { pipeline.play("burst", packet) }
            pipeline.incomingTransmissionEnded {
                pipeline.playIndicator(
                    AudioIndicator.PttQueued,
                ) {
                    captureActiveAtIndicatorEnd.set(pipeline.snapshot().capturing)
                    indicatorEnded.countDown()
                }
            }
            pipeline.start { true }
            pipeline.grantCapture()

            assertFalse("capture started before indicator ended", pipeline.snapshot().capturing)
            assertTrue("indicator did not end", indicatorEnded.await(5, TimeUnit.SECONDS))
            assertFalse(
                "capture was active when the indicator completed",
                captureActiveAtIndicatorEnd.get(),
            )
            val report = cueReport()
            assertTrue(
                "queued indicator did not start",
                report.contains("indicator started type=PttQueued"),
            )
            assertTrue(
                "queued indicator did not end",
                report.contains("indicator ended type=PttQueued"),
            )
            assertFalse(
                "queued indicator failed",
                report.contains("indicator failure type=PttQueued"),
            )
            waitUntil { pipeline.snapshot().capturing }

            val stopped = CountDownLatch(1)
            pipeline.stopCapture(stopped::countDown)
            assertTrue("capture did not stop", stopped.await(5, TimeUnit.SECONDS))
        } finally {
            closeAndAwait(pipeline)
        }
    }

    @Test
    fun rejectedIndicatorWaitsForAlreadyStartedQueuedTap() {
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val pipeline = observedPipeline(context)
        val rejectedEnded = CountDownLatch(1)
        try {
            pipeline.setSessionActive(true)
            assertTrue(
                "audio route did not settle",
                waitForCondition(4_000) { pipeline.routeStatus.value != AudioRouteStatus.Preparing },
            )
            pipeline.startQueuedCue()
            assertTrue(
                "queued tap did not start",
                waitForCondition(1_000) { queuedTapStarts().isNotEmpty() },
            )

            pipeline.stopQueuedCue()
            pipeline.playIndicator(AudioIndicator.PttRejected, rejectedEnded::countDown)

            assertTrue("rejected indicator did not finish", rejectedEnded.await(4, TimeUnit.SECONDS))
            val events = cueReport().lineSequence().toList()
            val queuedEnd = events.indexOfFirst { it.contains("indicator ended type=PttQueued") }
            val rejectedStart = events.indexOfFirst { it.contains("indicator started type=PttRejected") }
            assertTrue("queued tap did not finish", queuedEnd >= 0)
            assertTrue("rejected indicator overlapped queued tap", rejectedStart > queuedEnd)
        } finally {
            closeAndAwait(pipeline)
        }
    }

    @Test
    fun fullAudioStopCancelsActiveQueuedCueAndFutureTaps() {
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val firstStarted = CountDownLatch(1)
        val allowFirst = CountDownLatch(1)
        val held = AtomicBoolean()
        val pipeline = observedPipeline(context) { observation ->
            if (observation.phase == CuePhase.Started && observation.indicator == AudioIndicator.PttQueued &&
                held.compareAndSet(false, true)) {
                firstStarted.countDown()
                check(allowFirst.await(5, TimeUnit.SECONDS))
            }
        }
        val stopped = CountDownLatch(1)
        var closeRequested = false
        try {
            pipeline.setSessionActive(true)
            pipeline.startQueuedCue()
            assertTrue(
                "queued tap did not start",
                firstStarted.await(1_000, TimeUnit.MILLISECONDS),
            )
            val startsBeforeStop = queuedTapStarts().size
            closeRequested = true
            pipeline.close(stopped::countDown)
            allowFirst.countDown()

            assertTrue("full audio stop did not finish", stopped.await(4, TimeUnit.SECONDS))
            assertAudioWorkersTerminated(pipeline)
            assertEquals(
                "queued cue continued after full audio stop",
                startsBeforeStop,
                queuedTapStarts().size,
            )
        } finally {
            allowFirst.countDown()
            if (!closeRequested) pipeline.close(stopped::countDown)
            assertTrue("audio pipeline did not close", stopped.await(8, TimeUnit.SECONDS))
            runBlocking { pipeline.awaitCleanup() }
        }
    }

    @Test
    fun interruptedPlaybackReleasesTrackBeforeGrantedCaptureStarts() {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        val context = instrumentation.targetContext
        instrumentation.uiAutomation.grantRuntimePermission(
            context.packageName,
            Manifest.permission.RECORD_AUDIO,
        )
        val pipeline = observedPipeline(context)
        val oldDrainCallback = CountDownLatch(1)
        val lifecycle = CopyOnWriteArrayList<AudioLifecycleObservation>()
        val firstPcmObserved = CountDownLatch(1)
        val allowPlaybackCleanup = CountDownLatch(1)
        val captureStarting = CountDownLatch(1)
        val playbackThread = AtomicReference<Thread?>()
        val captureThread = AtomicReference<Thread?>()
        val playbackPriority = AtomicInteger(Int.MAX_VALUE)
        val capturePriority = AtomicInteger(Int.MAX_VALUE)
        val captureFrames = AtomicInteger()
        val captureAfterReads = CountDownLatch(1)
        val captureWorkerFailure = AtomicReference<String?>()
        pipeline.beforeCaptureEncode {
            if (Thread.currentThread().name != "ZenPttAudio" ||
                Process.getThreadPriority(Process.myTid()) != Process.THREAD_PRIORITY_AUDIO) {
                captureWorkerFailure.compareAndSet(null, "capture resumed outside its audio-priority worker")
            }
            if (captureFrames.incrementAndGet() >= 3) captureAfterReads.countDown()
        }
        val held = AtomicBoolean()
        pipeline.observeLifecycle { observation ->
            lifecycle += observation
            if (observation == AudioLifecycleObservation.CaptureStarting) {
                captureThread.set(Thread.currentThread())
                capturePriority.set(Process.getThreadPriority(Process.myTid()))
                captureStarting.countDown()
            }
        }
        pipeline.observePlayback { observation ->
            if (observation is PlaybackObservation.Pcm && held.compareAndSet(false, true)) {
                playbackThread.set(Thread.currentThread())
                playbackPriority.set(Process.getThreadPriority(Process.myTid()))
                firstPcmObserved.countDown()
                assertTrue(allowPlaybackCleanup.await(5, TimeUnit.SECONDS))
            }
        }
        try {
            pipeline.setSessionActive(true)
            val packet = OpusEncoder().use { encoder ->
                var encoded: ByteArray? = null
                repeat(10) {
                    if (encoded == null) {
                        encoded = encoder.encode(ByteArray(AudioConstants.PCM_BYTES_PER_FRAME))
                            .firstOrNull()
                    }
                }
                requireNotNull(encoded)
            }
            pipeline.incomingTransmissionStarted()
            repeat(40) { assertTrue(pipeline.play("burst", packet)) }
            pipeline.incomingTransmissionEnded(oldDrainCallback::countDown)
            assertTrue("playback PCM was not reached", firstPcmObserved.await(5, TimeUnit.SECONDS))

            pipeline.interruptIncomingPlayback()
            pipeline.start { true }
            pipeline.grantCapture()

            // Grant has returned while playback still owns its track. The lifecycle
            // journal below also catches a start racing with release of this barrier.
            assertEquals("capture started while playback was blocked", 1L, captureStarting.count)
            allowPlaybackCleanup.countDown()
            assertTrue(
                "capture did not reach AudioRecord start",
                captureStarting.await(5, TimeUnit.SECONDS),
            )
            assertTrue("capture did not produce after read/pacing", captureAfterReads.await(5, TimeUnit.SECONDS))
            assertEquals(null, captureWorkerFailure.get())
            assertEquals(Process.THREAD_PRIORITY_AUDIO, playbackPriority.get())
            assertEquals(Process.THREAD_PRIORITY_AUDIO, capturePriority.get())
            assertEquals("ZenPttAudio", playbackThread.get()?.name)
            assertEquals("ZenPttAudio", captureThread.get()?.name)
            val playbackReleased = lifecycle.indexOf(AudioLifecycleObservation.PlaybackReleased)
            val captureStarting = lifecycle.indexOf(AudioLifecycleObservation.CaptureStarting)
            assertTrue(
                "AudioTrack was not released before AudioRecord start: $lifecycle",
                playbackReleased >= 0 && playbackReleased < captureStarting,
            )

            val stopped = CountDownLatch(1)
            pipeline.stopCapture(stopped::countDown)
            assertTrue("capture did not stop", stopped.await(5, TimeUnit.SECONDS))
            runBlocking { pipeline.awaitCleanup() }
            assertEquals("cancelled playback invoked its stale drain callback", 1L, oldDrainCallback.count)
            assertTrue(pipeline.snapshot().playbackStops >= 1)
        } finally {
            allowPlaybackCleanup.countDown()
            pipeline.observePlayback(null)
            pipeline.observeLifecycle(null)
            closeAndAwait(pipeline)
            assertAudioWorkersTerminated(pipeline)
        }
    }

    @Test
    fun blockedCaptureDoesNotBlockPlaybackOrItsTimers() {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        val context = instrumentation.targetContext
        instrumentation.uiAutomation.grantRuntimePermission(context.packageName, Manifest.permission.RECORD_AUDIO)
        val pipeline = observedPipeline(context)
        val captureEntered = CountDownLatch(1)
        val releaseCapture = CountDownLatch(1)
        val held = AtomicBoolean()
        val captureHoldExpired = AtomicBoolean()
        val captureFailure = AtomicReference<AudioCaptureFailure?>()
        val playbackFailure = AtomicReference<String?>()
        val consumed = AtomicInteger()
        val pcmFrames = AtomicInteger()
        val drained = CountDownLatch(1)
        pipeline.beforeCaptureEncode {
            if (held.compareAndSet(false, true)) {
                captureEntered.countDown()
                if (!releaseCapture.await(10, TimeUnit.SECONDS)) captureHoldExpired.set(true)
            }
        }
        pipeline.observePlayback { if (it is PlaybackObservation.Pcm) pcmFrames.incrementAndGet() }
        try {
            val packet = OpusEncoder().use { encoder ->
                (0 until 10).firstNotNullOf { encoder.encode(ByteArray(AudioConstants.PCM_BYTES_PER_FRAME)).firstOrNull() }
            }
            pipeline.setSessionActive(true)
            pipeline.start({ true }, captureFailure::set)
            pipeline.grantCapture()
            assertTrue("capture did not reach the encode barrier", captureEntered.await(5, TimeUnit.SECONDS))
            pipeline.incomingTransmissionStarted()
            repeat(20) {
                assertTrue(pipeline.play("concurrent-burst", packet, { consumed.incrementAndGet() }, playbackFailure::set))
            }
            pipeline.incomingTransmissionEnded(drained::countDown, { playbackFailure.set("drain_failure"); drained.countDown() })
            assertTrue("blocked capture starved playback or its drain timer", drained.await(4, TimeUnit.SECONDS))
            assertEquals("capture hold was released before playback drained", 1L, releaseCapture.count)
            assertFalse("capture hold watchdog expired", captureHoldExpired.get())
            assertEquals(null, captureFailure.get())
            assertEquals(null, playbackFailure.get())
            assertEquals(20, pcmFrames.get())
            assertEquals(20, consumed.get())
            assertEquals(0, pipeline.playbackQueuedFrames())
        } finally {
            releaseCapture.countDown()
            closeAndAwait(pipeline)
            assertAudioWorkersTerminated(pipeline)
        }
    }

    @Test
    fun stopCaptureCancelsIndicatorBarrierWait() {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        val context = instrumentation.targetContext
        instrumentation.uiAutomation.grantRuntimePermission(
            context.packageName,
            Manifest.permission.RECORD_AUDIO,
        )
        val indicatorEnded = CountDownLatch(1)
        val captureStarted = AtomicBoolean()
        val pipeline = observedPipeline(context).apply {
            observeLifecycle { if (it == AudioLifecycleObservation.CaptureStarting) captureStarted.set(true) }
        }
        try {
            pipeline.playIndicator(AudioIndicator.TransmissionInterrupted, indicatorEnded::countDown)
            pipeline.start { true }
            pipeline.grantCapture()

            val stopped = CountDownLatch(1)
            pipeline.stopCapture(stopped::countDown)

            assertTrue("barrier wait did not cancel", stopped.await(5, TimeUnit.SECONDS))
            assertTrue("indicator did not complete", indicatorEnded.await(5, TimeUnit.SECONDS))
            assertFalse("capture started after cancellation", captureStarted.get())
            assertFalse("capture started after cancellation", pipeline.snapshot().capturing)
        } finally {
            closeAndAwait(pipeline)
        }
    }

    @Test
    fun playbackTrackStartsWithinTheWriteAheadLimit() {
        val minimum = AudioTrack.getMinBufferSize(
            AudioConstants.PLAYBACK_SAMPLE_RATE,
            AudioFormat.CHANNEL_OUT_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        )
        val track = voiceAudioTrackBuilder()
            .setBufferSizeInBytes(maxOf(minimum, AudioConstants.PLAYBACK_PCM_BYTES_PER_FRAME * 4))
            .build()
        try {
            assertEquals(AudioTrack.STATE_INITIALIZED, track.state)
            val requested = playbackStartThresholdFrames(track.bufferCapacityInFrames, minimum)
            val actual = track.setStartThresholdInFrames(requested)
            assertTrue("invalid playback threshold: $actual", actual in requested..4_800)
            track.play()
            val pcm = ByteArray(AudioConstants.PLAYBACK_PCM_BYTES_PER_FRAME * 5)
            var written = 0
            while (written < pcm.size) {
                val count = track.write(
                    pcm,
                    written,
                    pcm.size - written,
                    AudioTrack.WRITE_BLOCKING,
                )
                assertTrue("playback write failed: $count", count > 0)
                written += count
            }
            assertTrue(
                "playback head did not advance capacity=${track.bufferCapacityInFrames} threshold=$actual",
                waitForCondition { track.playbackHeadPosition > 0 },
            )
            assertEquals("playback startup underrun", 0, track.underrunCount)
        } finally {
            runCatching { track.stop() }
            track.release()
        }
        val pipeline = observedPipeline(InstrumentationRegistry.getInstrumentation().targetContext)
        val consumed = AtomicInteger()
        val failure = AtomicReference<String?>()
        val drained = CountDownLatch(1)
        val completions = AtomicInteger()
        try {
            val packet = OpusEncoder().use { encoder ->
                (0 until 10).firstNotNullOf { encoder.encode(ByteArray(AudioConstants.PCM_BYTES_PER_FRAME)).firstOrNull() }
            }
            pipeline.setSessionActive(true)
            pipeline.incomingTransmissionStarted()
            for (burst in listOf("short-first", "short-second")) {
                assertTrue(pipeline.play(burst, packet, { consumed.incrementAndGet() }, failure::set))
            }
            pipeline.incomingTransmissionEnded({
                completions.incrementAndGet()
                drained.countDown()
            }, {
                failure.set("short_drain_failed")
                drained.countDown()
            })
            assertTrue("short bursts did not drain", drained.await(4, TimeUnit.SECONDS))
            assertEquals(null, failure.get())
            assertEquals(2, consumed.get())
            assertEquals(1, completions.get())
            assertEquals(0, pipeline.playbackQueuedFrames())
        } finally {
            closeAndAwait(pipeline)
        }
    }

    private val cueObservations = CopyOnWriteArrayList<CueObservation>()

    private fun observedPipeline(context: android.content.Context, onCue: (CueObservation) -> Unit = {}) = AudioPipeline(context).also { pipeline ->
        pipeline.observeCues { observation ->
            cueObservations.add(observation)
            while (cueObservations.size > 256) cueObservations.removeAt(0)
            onCue(observation)
        }
    }

    // Existing timing assertions keep the same event boundaries, with monotonic
    // timestamps from the explicit test observer instead of a production history.
    private fun cueReport(): String = cueObservations.joinToString("\n") { observation ->
        val event = when (observation.phase) {
            CuePhase.Queued -> "queued_cue started"
            CuePhase.Started -> "indicator started"
            CuePhase.Ended -> "indicator ended"
            CuePhase.Failed -> "indicator failure"
            CuePhase.Trace -> observation.detail
        }
        "${observation.atMs} ${observation.detail.ifEmpty { "$event type=${observation.indicator?.name}" }}"
    }

    private fun queuedTapStarts(): List<Long> = cueReport()
        .lineSequence()
        .filter { it.contains("indicator started type=PttQueued") }
        .map { it.substringBefore(' ').toLong() }
        .toList()

    private fun waitUntil(condition: () -> Boolean) = assertTrue(waitForCondition(condition = condition))

    private fun assertAudioWorkersTerminated(pipeline: AudioPipeline) {
        val field = AudioPipeline::class.java.getDeclaredField("audioDispatcher").apply { isAccessible = true }
        val executor = (field.get(pipeline) as ExecutorCoroutineDispatcher).executor as ScheduledThreadPoolExecutor
        assertTrue("closed audio workers are still alive", executor.awaitTermination(1, TimeUnit.SECONDS))
    }

    private fun closeAndAwait(pipeline: AudioPipeline) {
        val closed = CountDownLatch(1)
        pipeline.close(closed::countDown)
        assertTrue("audio pipeline did not close", closed.await(8, TimeUnit.SECONDS))
        runBlocking { pipeline.awaitCleanup() }
    }

    private fun waitForCondition(
        timeoutMs: Long = 1_000,
        condition: () -> Boolean,
    ): Boolean {
        repeat((timeoutMs / 10).toInt().coerceAtLeast(1)) {
            if (condition()) return true
            Thread.sleep(10)
        }
        return condition()
    }
}
