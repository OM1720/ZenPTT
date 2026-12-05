// Coordinates routing, capture, playback, local cues, and idle power saving through AudioGate.
// Serializes cleanup and phrase-boundary route changes; protocol state lives in ChannelViewModel.
package app.zenptt

import android.content.Context
import android.media.AudioDeviceInfo
import android.os.Process
import android.os.SystemClock
import android.util.Log
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.asCoroutineDispatcher
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.flow.StateFlow
import java.util.concurrent.ScheduledThreadPoolExecutor
import java.util.concurrent.atomic.AtomicLong

enum class AudioRouteStatus(val label: String) {
    Inactive("Inactive"),
    Preparing("Preparing"),
    BluetoothHeadset("Bluetooth headset"),
    Phone("Phone"),
    Standby("Power-saving standby"),
    Unavailable("Unavailable"),
}

internal data class AudioPipelineSnapshot(
    val routeStatus: AudioRouteStatus,
    val capturing: Boolean,
    val queuedFrames: Int,
    val maxQueuedFrames: Int,
    val playbackGeneration: Long,
    val playbackStarts: Int,
    val playbackStops: Int,
    val playbackStopReason: String,
    val playbackMaxWriteAheadMs: Long,
)

internal enum class AudioLifecycleObservation {
    CaptureStarting,
    CaptureReleased,
    PlaybackReleased,
}

internal enum class CuePhase { Queued, Started, Ended, Failed, Trace }
internal data class CueObservation(
    val phase: CuePhase,
    val indicator: AudioIndicator?,
    val atMs: Long,
    val detail: String = "",
)

internal fun cueObservation(message: String, atMs: Long): CueObservation? {
    val phase = when {
        message.startsWith("indicator started") -> CuePhase.Started
        message.startsWith("indicator ended") -> CuePhase.Ended
        message.startsWith("indicator failure") -> CuePhase.Failed
        message.startsWith("indicator ") || message.startsWith("queued_cue ") -> CuePhase.Trace
        else -> return null
    }
    val indicator = AudioIndicator.entries.firstOrNull { message.contains("type=${it.name}") }
    return CueObservation(phase, indicator, atMs, message)
}


class AudioPipeline(context: Context) : AudioGate {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    // Native audio must keep its priority across suspensions without changing shared IO workers.
    private val audioDispatcher = ScheduledThreadPoolExecutor(2) { task ->
        Thread({
            runCatching { Process.setThreadPriority(Process.THREAD_PRIORITY_AUDIO) }
                .onFailure { Log.e(TAG, "audio_thread_priority_failed", it) }
            task.run()
        }, "ZenPttAudio")
    }.asCoroutineDispatcher()
    @Volatile var onDiagnostic: (String, Map<String, Any>) -> Unit = { _, _ -> }
    @Volatile
    private var playbackObserver: ((PlaybackObservation) -> Unit)? = null
    @Volatile
    private var playbackStartBarrier: (suspend () -> Unit)? = null
    @Volatile
    private var lifecycleObserver: ((AudioLifecycleObservation) -> Unit)? = null
    @Volatile private var cueObserver: ((CueObservation) -> Unit)? = null
    @Volatile private var captureEncodeObserver: ((ByteArray) -> Unit)? = null
    @Volatile private var diagnosticObserver: ((String) -> Unit)? = null
    private val routeController = AudioRouteController(context, ::recordDiagnostic)
    private val capture = AudioCapture(
        routeController,
        ::recordDiagnostic,
        ::recordRouteFailure,
        { observation -> lifecycleObserver?.invoke(observation) },
        { pcm -> captureEncodeObserver?.invoke(pcm) },
    )
    private val indicatorPlayer = AudioIndicatorPlayer(routeController, ::recordDiagnostic)
    private val playback = AudioPlayback(
        MAX_BUFFERED_AUDIO_FRAMES,
        routeController,
        ::recordDiagnostic,
        { observation -> playbackObserver?.invoke(observation) },
        ::awaitPlaybackWake,
        { observation -> lifecycleObserver?.invoke(observation) },
    )
    val routeStatus: StateFlow<AudioRouteStatus> = routeController.status
    private var routeChangeJob: Job? = null
    private var playbackBeforeRouteChange: Job? = null
    private var preparingRouteChange = false
    var onInputRouteLost: () -> Unit = {}

    init {
        routeController.devicesChanged = { lost ->
            scope.launch(Dispatchers.Main.immediate) {
                if (lost && capture.isCapturing()) {
                    recordRouteFailure("disconnect", null, null)
                    onInputRouteLost()
                }
                if (lost && powerSaveState.isActive() && !powerSaveState.isSleeping()) {
                    scope.launch { routeController.prepare("device_disconnected", newPhrase = false) }
                }
                // Additions are considered by the next phrase, never by a competing audio job.
            }
        }
    }

    fun setHeadsetEnabled(enabled: Boolean) = routeController.setHeadsetEnabled(enabled)

    // New speech waits here; the current burst drains and its closing indicators finish first.
    internal fun atRouteBoundary(canApply: () -> Boolean, apply: () -> Boolean): Job {
        recordDiagnostic("route_change waiting_for_phrase")
        val work = synchronized(jobLock) {
            val barriers = listOfNotNull(routeChangeJob, captureJob, playbackJob, stopJob, sessionRouteJob)
            playbackBeforeRouteChange = playbackJob
            scope.launch(start = CoroutineStart.LAZY) {
                barriers.forEach { it.join() }
                try {
                    while (true) {
                        val cleanup = synchronized(jobLock) {
                            indicatorJobs.toList() + listOfNotNull(captureJob, stopJob)
                        }
                        cleanup.forEach { it.join() }
                        val applied = withContext(Dispatchers.Main.immediate) {
                            val ready = canApply() && synchronized(jobLock) {
                                if (indicatorJobs.isNotEmpty() || captureJob?.isActive == true ||
                                    stopJob?.isActive == true) false
                                else { preparingRouteChange = true; true }
                            }
                            if (ready) apply() else null
                        }
                        if (applied != null) {
                            if (applied && powerSaveState.isActive() && !powerSaveState.isSleeping()) {
                                routeController.prepare("settings")
                            }
                            recordDiagnostic("route_change applied=$applied")
                            break
                        }
                        delay(ROUTE_CHANGE_POLL_MS)
                    }
                } finally {
                    synchronized(jobLock) { preparingRouteChange = false }
                }
            }.also { routeChangeJob = it }
        }
        work.start()
        return work
    }


    override fun close() = close {}

    override fun close(onClosed: () -> Unit) {
        powerSaveState.setActive(false)
        idleMonitorJob?.cancel()
        synchronized(jobLock) { sessionRouteJob?.cancel(); routeChangeJob?.cancel() }
        routeController.unregister()
        stopInternal(onStopped = {}, onCleaned = {
            routeController.clear("close", AudioRouteStatus.Inactive, AudioRouteStatus.Inactive)
            audioDispatcher.close()
            runCatching(onClosed).onFailure { Log.e(TAG, "audio_close_callback_failed", it) }
            scope.cancel()
        })
    }

    override fun setPowerSaveTimeoutMinutes(minutes: Int) {
        val safeMinutes = minutes.coerceIn(
            MIN_POWER_SAVE_TIMEOUT_MINUTES,
            MAX_POWER_SAVE_TIMEOUT_MINUTES,
        )
        powerSaveTimeoutMs.set(safeMinutes * MILLIS_PER_MINUTE)
        powerSaveState.touch()
        if (powerSaveState.isActive() && !powerSaveState.isSleeping()) startIdleMonitor()
        recordDiagnostic("power_save timeout=${safeMinutes}m")
    }

    override fun onPttActivity() = recordActivity("ptt", doubleToneOnWake = true)

    override fun onPttReleased() {
        powerSaveState.clearDoubleTone()
    }

    override fun onIncomingAudioActivity() {
        powerSaveState.clearDoubleTone()
        recordActivity("incoming_audio", doubleToneOnWake = false)
    }

    override fun setSessionActive(active: Boolean) {
        if (!powerSaveState.setActive(active)) return
        DetailedTrace.emit(TraceEvent.Power) { TraceFacts(accepted = active) }
        if (active) routeController.setStatus(AudioRouteStatus.Preparing)
        idleMonitorJob?.cancel()
        synchronized(jobLock) {
            sessionRouteJob?.cancel()
            val barriers = listOfNotNull(stopJob, captureJob, playbackJob) +
                indicatorJobs.toList()
            sessionRouteJob = if (active) {
                scope.launch { routeController.prepare("session", newPhrase = false) }
            } else {
                scope.launch {
                    barriers.forEach { it.join() }
                    routeController.clear("session", AudioRouteStatus.Inactive, AudioRouteStatus.Inactive)
                }
            }
        }
        if (!active) routeController.setStatus(AudioRouteStatus.Inactive)
        if (active) startIdleMonitor()
        recordDiagnostic("session active=$active")
    }
    private class CaptureRequest(var granted: Boolean = false, var stopped: Boolean = false)
    private var captureRequest: CaptureRequest? = null
    private var captureJob: Job? = null
    private var playbackJob: Job? = null
    private var stopJob: Job? = null
    private var sessionRouteJob: Job? = null
    private var idleMonitorJob: Job? = null
    private var indicatorJob: Job? = null
    private var queuedCueTimerJob: Job? = null
    private var queuedHold: AudioIndicatorPlayer.QueuedHold? = null
    private val indicatorJobs = mutableSetOf<Job>()
    private val jobLock = Any()
    private val powerSaveState = AudioPowerSaveState(SystemClock::elapsedRealtime)
    private val powerSaveTimeoutMs = AtomicLong(DEFAULT_POWER_SAVE_TIMEOUT_MINUTES * MILLIS_PER_MINUTE)

    override fun playIndicator(indicator: AudioIndicator, onComplete: () -> Unit) {
        scheduleIndicator(indicator, onComplete)
    }

    override fun startQueuedCue() {
        val hold = synchronized(jobLock) {
            if (queuedHold != null) return
            val hold = AudioIndicatorPlayer.QueuedHold()
            val origin = SystemClock.elapsedRealtime()
            hold.schedule.start(origin)
            queuedHold = hold
            // Publish the actual schedule origin before any timer can run.
            runCatching { cueObserver?.invoke(CueObservation(CuePhase.Queued, null, origin)) }
            hold
        }
        scheduleNextQueuedCue(hold)
    }

    override fun stopQueuedCue() {
        synchronized(jobLock) { detachQueuedHold() }?.close()
    }

    override fun rejectQueuedCue() {
        synchronized(jobLock) {
            scheduleIndicator(AudioIndicator.PttRejected, {}, detachQueuedHold())
        }
    }

    private fun detachQueuedHold(): AudioIndicatorPlayer.QueuedHold? =
        queuedHold?.also {
            it.finishTaps()
            queuedHold = null
            queuedCueTimerJob?.cancel()
            queuedCueTimerJob = null
            recordDiagnostic("queued_cue stopped")
        }

    private fun scheduleNextQueuedCue(hold: AudioIndicatorPlayer.QueuedHold) {
        val timer = synchronized(jobLock) {
            if (queuedHold !== hold) return
            val now = SystemClock.elapsedRealtime()
            val dueAt = hold.schedule.nextBoundary(now)
            recordDiagnostic("queued_cue scheduled due=$dueAt")
            scope.launch(audioDispatcher, start = CoroutineStart.LAZY) {
                delay((dueAt - SystemClock.elapsedRealtime()).coerceAtLeast(0L))
                val played = synchronized(jobLock) {
                    if (queuedHold !== hold) return@launch
                    recordDiagnostic("queued_cue dispatched due=$dueAt")
                    queuedCueTimerJob = null
                    if (indicatorJob != null) {
                        recordDiagnostic("queued_cue skipped due=$dueAt busy=true")
                        false
                    } else {
                        scheduleIndicator(AudioIndicator.PttQueued, { scheduleNextQueuedCue(hold) }, hold)
                        true
                    }
                }
                if (!played) scheduleNextQueuedCue(hold)
            }.also { queuedCueTimerJob = it }
        }
        timer.start()
    }

    override fun incomingTransmissionStartedAfterIndicator(indicator: AudioIndicator) {
        synchronized(jobLock) {
            playback.transmissionStarted()
            scheduleIndicator(indicator, onComplete = {})
            if (powerSaveState.canPrepareIncoming(powerSaveTimeoutMs.get())) startPlaybackLocked()
        }
    }

    private fun scheduleIndicator(
        indicator: AudioIndicator,
        onComplete: () -> Unit,
        hold: AudioIndicatorPlayer.QueuedHold? = null,
    ) {
        val job = synchronized(jobLock) {
            val previous = indicatorJob
            val routeBarrier = routeChangeJob.takeIf { preparingRouteChange }
            lateinit var work: Job
            val dispatcher = if (hold == null) Dispatchers.IO else audioDispatcher
            work = scope.launch(dispatcher, start = CoroutineStart.LAZY) {
                previous?.join()
                routeBarrier?.join()
                var complete = false
                try {
                    indicatorPlayer.play(indicator, hold)
                    complete = true
                } catch (error: kotlinx.coroutines.CancellationException) {
                    throw error
                } catch (error: Exception) {
                    complete = true
                    recordDiagnostic(
                        "indicator failure type=${indicator.name} " +
                            "${error.javaClass.simpleName}:${error.message}",
                    )
                    Log.e(TAG, "audio_indicator_failed", error)
                } finally {
                    if (complete) runCatching(onComplete).onFailure {
                        Log.e(TAG, "audio_indicator_callback_failed", it)
                    }
                    synchronized(jobLock) {
                        indicatorJobs.remove(work)
                        if (indicatorJob === work) indicatorJob = null
                    }
                }
            }
            indicatorJob = work
            indicatorJobs += work
            if (hold != null && indicator == AudioIndicator.PttRejected) {
                work.invokeOnCompletion { hold.close() }
            }
            work
        }
        job.start()
    }

    override fun incomingTransmissionStarted() {
        synchronized(jobLock) {
            playback.transmissionStarted()
            // Prepare the existing worker while the sender is preparing its first media.
            if (powerSaveState.canPrepareIncoming(powerSaveTimeoutMs.get())) startPlaybackLocked()
        }
    }

    override fun incomingTransmissionEnded(onPlaybackDrained: () -> Unit) {
        incomingTransmissionEnded(onPlaybackDrained, {})
    }

    override fun incomingTransmissionEnded(onPlaybackDrained: () -> Unit, onPlaybackFailed: () -> Unit) {
        val immediateCallback = synchronized(jobLock) {
            val callback = playback.transmissionEnded(playbackJob?.isActive == true, onPlaybackDrained, onPlaybackFailed)
            if (callback == null) startPlaybackLocked()
            callback
        }
        immediateCallback?.let(playback::completeImmediately)
    }

    override fun start(sender: (ByteArray) -> Boolean) = start(sender, onFailure = {})

    override fun start(sender: (ByteArray) -> Boolean, onFailure: (AudioCaptureFailure) -> Unit) {
        synchronized(jobLock) {
            if (captureJob?.isActive == true) return
            val request = CaptureRequest().also { captureRequest = it }
            val stopBarrier = stopJob
            val playbackBarrier = if (routeChangeJob?.isActive == true && !preparingRouteChange)
                playbackBeforeRouteChange else playbackJob
            // A previously queued PTT grant must finish on the old route before a pending change.
            val routeBarrier = routeChangeJob.takeIf { preparingRouteChange }
            captureJob = scope.launch {
                routeBarrier?.join()
                stopBarrier?.join()
                playbackBarrier?.join()
                val indicatorBarrier = synchronized(jobLock) { indicatorJob }
                indicatorBarrier?.join()
                val active = synchronized(jobLock) {
                    if (captureRequest !== request || request.stopped) false else {
                        // Old worker cleanup finishes before the new recorder flags are initialized.
                        capture.prepareForRequest()
                        if (request.granted) capture.grant()
                        true
                    }
                }
                if (active) capture(sender, onFailure)
            }
        }
    }

    override fun setCapturePermit(permit: () -> Boolean) { capture.canProduce = permit }

    override fun grantCapture() = synchronized(jobLock) {
        captureRequest?.takeUnless { it.stopped }?.let { it.granted = true; capture.grant() }
        Unit
    }

    override fun stopCapture(onStopped: () -> Unit) {
        val cleanup = synchronized(jobLock) {
            captureRequest?.stopped = true
            capture.requestStop()
            val previousStop = stopJob
            val captureWork = captureJob
            captureJob = null
            scope.launch(start = CoroutineStart.LAZY) {
                previousStop?.join()
                captureWork?.join()
                runCatching(onStopped).onFailure {
                    Log.e(TAG, "audio_capture_stop_callback_failed", it)
                }
            }.also { stopJob = it }
        }
        cleanup.start()
    }

    override fun stop(onStopped: () -> Unit) = stopCapture(onStopped)

    private fun stopInternal(
        onStopped: () -> Unit,
        onCleaned: () -> Unit,
    ) {
        synchronized(jobLock) { captureRequest?.stopped = true; capture.requestStop() }
        stopQueuedCue()
        val cleanup = synchronized(jobLock) {
            val failedPlaybackCallbacks = playback.stop()
            val previousStop = stopJob
            val captureWork = captureJob
            val playbackWork = playbackJob
            val indicatorWork = indicatorJobs.toList()
            captureJob = null
            playbackJob = null
            indicatorJob = null
            indicatorJobs.clear()
            captureWork?.cancel()
            playbackWork?.cancel()
            indicatorWork.forEach(Job::cancel)
            scope.launch(start = CoroutineStart.LAZY) {
                previousStop?.join()
                captureWork?.join()
                playbackWork?.join()
                failedPlaybackCallbacks.forEach(playback::completeImmediately)
                indicatorWork.forEach { it.join() }
                runCatching(onStopped).onFailure { Log.e(TAG, "audio_stop_callback_failed", it) }
                runCatching(onCleaned).onFailure { Log.e(TAG, "audio_cleanup_callback_failed", it) }
            }.also { stopJob = it }
        }
        cleanup.start()
    }

    override fun play(burstId: String, message: ByteArray): Boolean = synchronized(jobLock) {
        playback.enqueue(burstId, message.copyOf()).also { accepted ->
            if (accepted) startPlaybackLocked()
        }
    }

    override fun play(burstId: String, message: ByteArray, consumed: () -> Unit, lost: (String) -> Unit): Boolean = synchronized(jobLock) {
        playback.enqueue(burstId, message, consumed, lost).also { if (it) startPlaybackLocked() }
    }

    override fun playLoss(burstId: String, frameCount: Int): Boolean = synchronized(jobLock) {
        playback.enqueueLoss(burstId, frameCount).also { accepted ->
            if (accepted) startPlaybackLocked()
        }
    }

    override fun playbackQueuedFrames(): Int = playback.snapshot().queuedFrames

    override fun playbackBacklogEmpty(): Boolean = playback.backlogEmpty()
    override fun drainPlaybackPrefix(burstId: String) = playback.drainPrefix(burstId)

    internal fun observePlayback(observer: ((PlaybackObservation) -> Unit)?) {
        playbackObserver = observer
    }

    internal fun beforeCaptureEncode(observer: ((ByteArray) -> Unit)?) {
        check(!capture.isCapturing()) { "Capture instrumentation must be bound before capture" }
        captureEncodeObserver = observer
    }

    internal fun setPlaybackStartBarrier(barrier: (suspend () -> Unit)?) {
        playbackStartBarrier = barrier
    }

    internal fun observeLifecycle(observer: ((AudioLifecycleObservation) -> Unit)?) {
        lifecycleObserver = observer
    }

    internal fun observeCues(observer: ((CueObservation) -> Unit)?) { cueObserver = observer }

    internal fun observeDiagnostics(observer: ((String) -> Unit)?) { diagnosticObserver = observer }

    internal suspend fun awaitCleanup() {
        val work = synchronized(jobLock) {
            listOfNotNull(stopJob, captureJob, playbackJob) + indicatorJobs.toList()
        }
        work.forEach { it.join() }
    }

    override fun interruptIncomingPlayback() {
        val (work, callbacks) = synchronized(jobLock) { playbackJob to playback.stop() }
        work?.cancel()
        if (work == null) callbacks.forEach(playback::completeImmediately)
        else work.invokeOnCompletion { callbacks.forEach(playback::completeImmediately) }
        recordDiagnostic("playback interrupted for PTT")
    }

    private fun startPlaybackLocked() {
        if (playbackJob?.isActive == true) return
        val stopBarrier = stopJob
        val indicatorBarrier = indicatorJob
        val routeBarrier = routeChangeJob
        val job = scope.launch(start = CoroutineStart.LAZY) {
            routeBarrier?.join()
            stopBarrier?.join()
            indicatorBarrier?.join()
            playback(requireNotNull(currentCoroutineContext()[Job]))
        }
        playbackJob = job
        job.start()
    }

    private suspend fun capture(
        sender: (ByteArray) -> Boolean,
        onFailure: (AudioCaptureFailure) -> Unit,
    ) {
        synchronized(jobLock) { sessionRouteJob }?.join()
        val routeReady = routeController.prepare("capture")
        DetailedTrace.emit(TraceEvent.Route) { TraceFacts(accepted = routeReady, reason = TraceReason.Start) }
        try {
            val failure = if (routeReady) {
                withContext(audioDispatcher) {
                    capture.run(sender, powerSaveState::consumeGrantToneCount)
                }
            } else {
                recordRouteFailure("requesting", null, null)
                AudioCaptureFailure.RouteUnavailable
            }
            if (failure != null) runCatching { onFailure(failure) }.onFailure {
                Log.e(TAG, "audio_capture_failure_callback_failed", it)
            }
        } catch (error: kotlinx.coroutines.CancellationException) {
            throw error
        } catch (error: Exception) {
            recordDiagnostic("capture pipeline_failure ${error.javaClass.simpleName}:${error.message}")
            runCatching { onFailure(AudioCaptureFailure.RecorderUnavailable) }.onFailure {
                Log.e(TAG, "audio_capture_failure_callback_failed", it)
            }
        } finally {
            if (!powerSaveState.isActive()) {
                routeController.clear("capture", AudioRouteStatus.Inactive, AudioRouteStatus.Inactive)
            }
        }
    }

    private suspend fun awaitPlaybackWake() {
        // Inactive-session cleanup waits for this playback, so only join an active wake.
        val wake = synchronized(jobLock) { sessionRouteJob.takeIf { powerSaveState.isActive() } }
        wake?.join()
    }

    private suspend fun playback(owner: Job) {
        awaitPlaybackWake()
        playbackStartBarrier?.invoke()
        var failure: String? = null
        try {
            if (!playback.hasQueuedFrames()) {
                // Warming is best effort; first media must select and validate its route again.
                // Prime the phrase's SDK policy work before the receive buffer fills.
                val ready = routeController.prepare("playback_warm", newPhrase = true)
                recordDiagnostic("playback warmed ready=$ready")
            }
            withContext(audioDispatcher) { playback.run() }
        } catch (error: PlaybackRouteUnavailable) {
            failure = "route_unavailable"
            recordDiagnostic("playback route_unavailable")
        } catch (error: kotlinx.coroutines.CancellationException) {
            throw error
        } catch (error: Exception) {
            failure = "rendering_failure"
            recordDiagnostic("playback failure ${error.javaClass.simpleName}:${error.message}")
            Log.e(TAG, "audio_playback_failed", error)
        } finally {
            if (!powerSaveState.isActive()) {
                routeController.clear("playback", AudioRouteStatus.Inactive, AudioRouteStatus.Inactive)
            }
            val failedCallbacks = synchronized(jobLock) {
                val callbacks = failure?.let(playback::stop).orEmpty()
                if (playbackJob === owner) {
                    playbackJob = null
                    if (playback.hasQueuedEvents()) startPlaybackLocked()
                }
                callbacks
            }
            failedCallbacks.forEach(playback::completeImmediately)
        }
    }


    internal fun snapshot(): AudioPipelineSnapshot {
        val playbackSnapshot = playback.snapshot()
        return AudioPipelineSnapshot(
            routeStatus = routeStatus.value,
            capturing = capture.isCapturing(),
            queuedFrames = playbackSnapshot.queuedFrames,
            maxQueuedFrames = playbackSnapshot.maxQueuedFrames,
            playbackGeneration = playbackSnapshot.generation,
            playbackStarts = playbackSnapshot.starts,
            playbackStops = playbackSnapshot.stops,
            playbackStopReason = playbackSnapshot.stopReason,
            playbackMaxWriteAheadMs = playbackSnapshot.maxWriteAheadMs,
        )
    }

    override fun debugReport(): String {
        val routeFields = routeController.debugReportFields()
        return buildString {
            appendLine(routeFields.first())
            appendLine("audio.power_save_timeout=${powerSaveTimeoutMs.get() / MILLIS_PER_MINUTE}m")
            appendLine(
                "audio.power_save_state=" + when {
                    !powerSaveState.isActive() -> "inactive"
                    powerSaveState.isSleeping() -> "sleeping"
                    else -> "awake"
                },
            )
            appendLine("audio.playback_hard_limit=${PLAYBACK_HARD_LIMIT_MS}ms")
            playback.debugReportFields().forEach(::appendLine)
            routeFields.drop(1).forEach(::appendLine)
        }
    }

    private fun recordActivity(source: String, doubleToneOnWake: Boolean) {
        if (!powerSaveState.isActive()) return
        val wakeReason = synchronized(jobLock) {
            val wasSleeping = powerSaveState.isSleeping()
            if (!powerSaveState.activity(powerSaveTimeoutMs.get(), doubleToneOnWake)) {
                null
            } else {
                routeController.setStatus(AudioRouteStatus.Preparing)
                sessionRouteJob?.cancel()
                sessionRouteJob = scope.launch {
                    routeController.prepare("${source}_wake")
                }
                if (wasSleeping) "sleeping" else "expired_idle"
            }
        }
        if (wakeReason != null) {
            startIdleMonitor()
            recordDiagnostic(
                "power_save wake source=$source reason=$wakeReason double_tone=$doubleToneOnWake",
            )
        }
    }


    private fun startIdleMonitor() {
        idleMonitorJob?.cancel()
        idleMonitorJob = scope.launch {
            while (isActive && powerSaveState.isActive() && !powerSaveState.isSleeping()) {
                val timeoutMs = powerSaveTimeoutMs.get()
                val remainingMs = powerSaveState.remainingUntilSleep(timeoutMs)
                if (remainingMs > 0) {
                    delay(remainingMs)
                    continue
                }
                val audioBusy = capture.isCapturing() || synchronized(jobLock) {
                    captureJob?.isActive == true || playbackJob?.isActive == true || stopJob?.isActive == true
                }
                if (audioBusy) {
                    delay(IDLE_BUSY_RECHECK_MS)
                    continue
                }
                val enteredSleep = synchronized(jobLock) {
                    val currentAudioBusy = capture.isCapturing() ||
                        captureJob?.isActive == true || playbackJob?.isActive == true || stopJob?.isActive == true
                    if (!powerSaveState.tryEnterSleep(powerSaveTimeoutMs.get(), currentAudioBusy)) {
                        false
                    } else {
                        routeController.setStatus(AudioRouteStatus.Standby)
                        sessionRouteJob?.cancel()
                        sessionRouteJob = scope.launch {
                            routeController.clear(
                                "power_save",
                                AudioRouteStatus.Standby,
                                AudioRouteStatus.Unavailable,
                            )
                        }
                        true
                    }
                }
                if (enteredSleep) {
                    recordDiagnostic("power_save entered")
                    return@launch
                }
            }
        }
    }


    private fun recordRouteFailure(stage: String, expectedType: Int?, actualType: Int?) {
        runCatching { recordCaptureRouteFailure(stage, expectedType, actualType, onDiagnostic) }
    }

    private fun recordDiagnostic(message: String, fields: Map<String, Any> = emptyMap()) {
        diagnosticObserver?.let { observer -> runCatching { observer(message) } }
        // Explicit instrumentation observes cue boundaries without a retained
        // production trace or an enabled diagnostic uploader.
        cueObserver?.let { observer ->
            cueObservation(message, SystemClock.elapsedRealtime())?.let { observation ->
                runCatching { observer(observation) }
            }
        }
        val reason = when {
            message.startsWith("power_save") -> "power"
            message.startsWith("route") -> "settings"
            message.startsWith("capture") -> "microphone"
            message.startsWith("playback") -> "playback"
            message.startsWith("indicator failure") -> "playback"
            else -> return
        }
        runCatching { onDiagnostic(if (message.contains("failure")) "error" else "device_changed", fields + ("reason" to reason)) }
    }

    private companion object {
        const val TAG = "ZenPTT.Audio"
        const val PLAYBACK_HARD_LIMIT_MS = 4_000
        const val MAX_BUFFERED_AUDIO_FRAMES = PLAYBACK_HARD_LIMIT_MS / AudioConstants.FRAME_DURATION_MS
        const val IDLE_BUSY_RECHECK_MS = 1_000L
        const val ROUTE_CHANGE_POLL_MS = 25L
        const val MILLIS_PER_MINUTE = 60_000L
    }
}

internal class QueuedCueSchedule(
    private val intervalMs: Long = QUEUED_CUE_INTERVAL_MS,
) {
    private var nextAtMs: Long? = null
    private var initialBoundaryPending = false

    fun start(nowMs: Long) {
        nextAtMs = nowMs
        initialBoundaryPending = true
    }

    fun nextBoundary(nowMs: Long): Long {
        var dueAt = requireNotNull(nextAtMs)
        // The first slot is reserved at start; a later clock read must not skip it.
        if (!initialBoundaryPending) while (dueAt < nowMs) dueAt += intervalMs
        initialBoundaryPending = false
        nextAtMs = dueAt + intervalMs
        return dueAt
    }
}

private const val QUEUED_CUE_INTERVAL_MS = 800L

internal fun recordCaptureRouteFailure(
    stage: String,
    expectedType: Int?,
    actualType: Int?,
    record: (String, Map<String, Any>) -> Unit,
) {
    // Use only route families accepted by existing support servers. No device IDs leave the phone.
    fun route(type: Int?): String = when (type) {
        AudioDeviceInfo.TYPE_BUILTIN_MIC -> "phone"
        AudioDeviceInfo.TYPE_BLUETOOTH_SCO, AudioDeviceInfo.TYPE_BLE_HEADSET -> "bluetooth"
        AudioDeviceInfo.TYPE_WIRED_HEADSET, AudioDeviceInfo.TYPE_USB_HEADSET -> "headset"
        else -> "unknown"
    }

    if (expectedType != null) {
        record("device_changed", mapOf("reason" to "microphone", "state" to stage,
            "result" to "requesting", "route" to route(expectedType)))
    }
    val failure = mutableMapOf<String, Any>("reason" to "microphone", "state" to stage, "result" to "rejected")
    if (expectedType != null) {
        failure["route"] = route(actualType)
        failure["available"] = actualType != null
    }
    record("error", failure)
}
