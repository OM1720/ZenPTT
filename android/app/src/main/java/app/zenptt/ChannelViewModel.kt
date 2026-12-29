// Coordinates transport, PTT actions, audio recovery, deadlines, and published channel UI state.
// Serializes transitions while PttSession owns floor state and ReliableAudioState retains audio.
package app.zenptt

import app.zenptt.headset.*

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import java.util.concurrent.atomic.AtomicInteger
import kotlin.coroutines.CoroutineContext

enum class SessionStatus(val label: String) {
    Connecting("Connecting"),
    Ready("Ready"),
    Requesting("Requesting transmission"),
    Transmitting("Transmitting"),
    Releasing("Finishing transmission"),
    Receiving("Receiving"),
    Busy("Channel busy"),
    Reconnecting("Reconnecting"),
    ConnectionError("Connection error"),
    PlayingEcho("Playing echo"),
}

enum class AudioPathQuality { Good, Fair, Poor }

data class LinkMetrics(
    val rttMs: Long? = null,
    val pttGrantMs: Long? = null,
    val recentSequenceGaps: Long? = null,
)

enum class UiErrorTarget { Frequency, Server, PowerSave, General }

data class UiError(
    val id: Int,
    val target: UiErrorTarget,
    val message: String,
)

enum class PttNoticeKind { Queued, Rejected, Warning }

data class PttNotice(
    val id: Int,
    val kind: PttNoticeKind,
    val message: String,
)

data class ChannelUiState(
    val serverAddress: String = "",
    val channelCode: String = "",
    val frequencyChoices: List<String> = listOf(ECHO_CHANNEL),
    val powerSaveTimeoutMinutes: String = DEFAULT_POWER_SAVE_TIMEOUT_MINUTES.toString(),
    val headsetSettings: HeadsetSettings = HeadsetSettings(),
    val headsetChangePending: Boolean = false,
    val headsetSetupSaved: Int = 0,
    val currentChannel: String? = null,
    val participantCount: Int? = null,
    val status: SessionStatus = SessionStatus.Connecting,
    val audioPathQuality: AudioPathQuality = AudioPathQuality.Good,
    val playbackActive: Boolean = false,
    val linkMetrics: LinkMetrics = LinkMetrics(),
    val uiError: UiError? = null,
    val serverCheckStatus: String? = null,
    val connectionDetail: String? = null,
    val pttError: String? = null,
    val pendingPtt: Boolean = false,
    val pttNotice: PttNotice? = null,
    val playbackInterruptible: Boolean = false,
    val receiveFailure: ReceiveFailure? = null,
)

data class DiagnosticsUiState(
    val diagnosticsEnabled: Boolean = false,
    val diagnosticsPending: Boolean = false,
    val detailedTraceEnabled: Boolean = false,
    val detailedTraceStatus: String = "Off",
)

interface AudioGate {
    fun start(sender: (ByteArray) -> Boolean)
    fun start(sender: (ByteArray) -> Boolean, onFailure: (AudioCaptureFailure) -> Unit) = start(sender)
    fun setCapturePermit(permit: () -> Boolean) = Unit
    fun grantCapture() = Unit
    fun stopCapture(onStopped: () -> Unit = {}) = stop(onStopped)
    fun stop(onStopped: () -> Unit = {})
    fun play(burstId: String, message: ByteArray): Boolean
    fun play(burstId: String, message: ByteArray, consumed: () -> Unit, lost: (String) -> Unit): Boolean =
        false
    fun debugReport(): String = ""
    fun setSessionActive(active: Boolean) = Unit
    fun setPowerSaveTimeoutMinutes(minutes: Int) = Unit
    fun playIndicator(indicator: AudioIndicator, onComplete: () -> Unit = {}) = onComplete()
    fun startQueuedCue() = playIndicator(AudioIndicator.PttQueued)
    fun stopQueuedCue() = Unit
    fun rejectQueuedCue() {
        stopQueuedCue()
        playIndicator(AudioIndicator.PttRejected)
    }
    fun incomingTransmissionStarted() = Unit
    fun incomingTransmissionStartedAfterIndicator(indicator: AudioIndicator) {
        playIndicator(indicator) { incomingTransmissionStarted() }
    }
    fun incomingTransmissionEnded(onPlaybackDrained: () -> Unit = {}) = onPlaybackDrained()
    fun incomingTransmissionEnded(onPlaybackDrained: () -> Unit, onPlaybackFailed: () -> Unit) =
        incomingTransmissionEnded(onPlaybackDrained)
    fun playLoss(burstId: String, frameCount: Int): Boolean = true
    fun playbackQueuedFrames(): Int = 0
    fun playbackBacklogEmpty(): Boolean = playbackQueuedFrames() == 0
    fun drainPlaybackPrefix(burstId: String) = Unit
    fun interruptIncomingPlayback() = Unit
    fun onPttActivity() = Unit
    fun onPttReleased() = Unit
    fun onIncomingAudioActivity() = Unit
    fun close() = stop()
    fun close(onClosed: () -> Unit) { close(); onClosed() }
}

object NoOpAudioGate : AudioGate {
    override fun start(sender: (ByteArray) -> Boolean) = Unit
    override fun stop(onStopped: () -> Unit) = onStopped()
    override fun play(burstId: String, message: ByteArray) = true
}

class ChannelViewModel internal constructor(
    addressStore: ConnectionPreferences,
    private val connection: ConnectionClient,
    private val audio: AudioGate = NoOpAudioGate,
    private val ptt: PttSession = PttSession(),
    private val diagnostics: Diagnostics = Diagnostics(),
    healthClient: ServerHealthClient = NoOpServerHealthClient,
    private val nowMs: () -> Long = diagnostics::monotonicNowMs,
    diagnosticUploader: DiagnosticBatchUploader = OkHttpDiagnosticBatchUploader(),
    runtimeContext: CoroutineContext = Dispatchers.Default,
    private val onClosed: () -> Unit = {},
    private val diagnosticPolicyClient: DiagnosticPolicyClient? = null,
    diagnosticJournal: java.io.File? = null,
) : ConnectionListener {
    private val _state = MutableStateFlow(addressStore.loadInitialChannelState())
    private val _diagnosticsState = MutableStateFlow(DiagnosticsUiState())
    private val diagnosticSession = DiagnosticSession(_state.value.serverAddress, nowMs = nowMs, uploader = diagnosticUploader,
        changed = { enabled, pending ->
            _diagnosticsState.update { it.copy(diagnosticsEnabled = enabled, diagnosticsPending = pending) }
        }, journalFile = diagnosticJournal)
    private val pttNoticeGeneration = AtomicInteger()
    private val runtimeScope = CoroutineScope(SupervisorJob() + runtimeContext)
    private val pttTransitionLock = Any()
    private var diagnosticPolicyAddress = _state.value.serverAddress
    private var diagnosticPolicyRequest: Any? = null
    private var cancelDiagnosticPolicyRequest: (() -> Unit)? = null
    private var nextDiagnosticPolicyAt = 0L
    private var diagnosticPolicyOverriddenForTest = false
    private var remoteFloorId: String? = null
    private var pttAttemptDeadlineMs: Long? = null
    private var connectionPhase: ConnectionPhase = ConnectionPhase.Stopped
    private val outgoing = OutgoingTransmissionState()
    private var intakePaused = false
    private var closing = false
    private var resourcesClosed = false
    private var deactivateAfterPlayback = false
    private val incomingAudio: IncomingAudioStore = IncomingAudioStore(onFailure = { failure ->
        _state.update { it.copy(receiveFailure = failure, connectionDetail = "Receive ${failure.phase}: ${failure.cause} (${failure.firstSequence}-${failure.nextSequence})") }
    }, onCapacity = {
        if (intakePaused) runtimeScope.launch {
            synchronized(pttTransitionLock) {
                if (intakePaused && incomingAudio.hasCapacity()) {
                    intakePaused = false
                    connection.resumeIntake()
                }
            }
        }
    })
    private var playbackPhase: PlaybackPhase = PlaybackPhase.Idle
    private var nextPlaybackToken = 0L
    private var playbackPumpJob: Job? = null
    private var serverEpoch: ServerEpoch? = null
    private var resumePhase: ResumePhase = ResumePhase.None
    private var captureDeadlines: CaptureDeadlines? = null
    private var freshFrameDeadlineMs: Long? = null
    private var freshFrameJob: Job? = null
    private val captureStops = linkedMapOf<Long, Long>()
    private var nextCaptureStop = 0L
    private var audioLifecycleGeneration = 0L
    private var captureBurstId: String? = null
    val state: StateFlow<ChannelUiState> = _state.asStateFlow()
    val diagnosticsState: StateFlow<DiagnosticsUiState> = _diagnosticsState.asStateFlow()

    internal fun setDiagnosticsEnabled(enabled: Boolean, expiresAtMs: Long? = null,
                                       collectionId: String? = null, confirmed: Boolean = false) = synchronized(pttTransitionLock) {
        val wasEnabled = _diagnosticsState.value.diagnosticsEnabled
        diagnosticSession.setEnabled(enabled, expiresAtMs, collectionId, confirmed)
        if (enabled != wasEnabled) {
            DetailedTrace.emit(TraceEvent.Support) { TraceFacts(accepted = enabled) }
            if (enabled) recordDiagnosticState()
        }
    }

    private fun changeDiagnosticAddress(address: String) {
        if (address == diagnosticPolicyAddress) return
        cancelDiagnosticPolicy()
        diagnosticSession.changeAddress(address)
        diagnosticPolicyAddress = address
        nextDiagnosticPolicyAt = 0
        diagnosticPolicyOverriddenForTest = false
    }

    internal fun overrideDiagnosticPolicyForTest(enabled: Boolean) = synchronized(pttTransitionLock) {
        check(BuildConfig.DEBUG)
        // The native evidence fixture uses a WebSocket-only proxy.
        diagnosticPolicyOverriddenForTest = true
        cancelDiagnosticPolicy()
        setDiagnosticsEnabled(enabled)
    }

    private fun cancelDiagnosticPolicy() {
        diagnosticPolicyRequest = null
        cancelDiagnosticPolicyRequest?.invoke()
        cancelDiagnosticPolicyRequest = null
    }

    private fun refreshDiagnosticPolicy() {
        val client = diagnosticPolicyClient ?: return
        if (closing || diagnosticPolicyOverriddenForTest || diagnosticPolicyAddress.isBlank() || diagnosticPolicyRequest != null) return
        val startedAt = nowMs()
        if (startedAt < nextDiagnosticPolicyAt) return
        nextDiagnosticPolicyAt = startedAt + 20_000
        val request = Any()
        diagnosticPolicyRequest = request
        val cancel = client.read(diagnosticPolicyAddress) { policy ->
            synchronized(pttTransitionLock) {
                if (diagnosticPolicyRequest === request) {
                    diagnosticPolicyRequest = null
                    cancelDiagnosticPolicyRequest = null
                    val now = nowMs()
                    if (policy != null && now - startedAt < DIAGNOSTIC_POLICY_TIMEOUT_MS) {
                        setDiagnosticsEnabled(policy.enabled, now + 90_000, policy.collectionId, confirmed = true)
                    }
                }
            }
        }
        if (diagnosticPolicyRequest === request) cancelDiagnosticPolicyRequest = cancel
    }

    internal fun detailedTraceChanged(status: TraceStatus) = _diagnosticsState.update {
        it.copy(detailedTraceEnabled = status.enabled, detailedTraceStatus = status.label)
    }

    fun diagnosticSnapshot(): String = diagnosticSession.snapshot()
    fun recordDiagnostic(event: String, values: Map<String, Any> = emptyMap()) = diagnosticSession.record(event, values)

    private var connectionUxAttempt: Int? = null
    private var recoveryUxAttempt: Int? = null
    private var pttUxAttempt: Int? = null
    private var pttUxAwaitingFirstFrame = false

    private fun ux(action: String, state: String, attempt: Int? = null, vararg fields: Pair<String, Any>) {
        val values = mutableMapOf<String, Any>("action" to action, "state" to state)
        attempt?.let { values["attempt"] = it }
        values.putAll(fields)
        recordDiagnostic("ux", values)
    }

    fun beginConnectionAttempt(source: String) = synchronized(pttTransitionLock) {
        connectionUxAttempt = diagnosticSession.nextAttempt()
        ux("connect", "new_attempt", connectionUxAttempt, "source" to source)
    }

    fun connectionAttemptFailed(reason: String) = synchronized(pttTransitionLock) {
        ux("connect", "displayed", connectionUxAttempt, "result" to "failed", "reason" to reason)
        connectionUxAttempt = null
    }

    fun beginPttAttempt(source: String): Int {
        val attempt = diagnosticSession.nextAttempt()
        ux("ptt", "new_attempt", attempt, "source" to source)
        return attempt
    }

    fun pttPermissionDenied(source: String) {
        val attempt = beginPttAttempt(source)
        ux("ptt", "displayed", attempt, "result" to "denied", "reason" to "microphone")
    }

    fun pttStartFailed(attempt: Int) = ux("ptt", "displayed", attempt, "result" to "failed", "reason" to "failed_to_start")

    private val socketGeneration: Long
        get() = serverEpoch?.generation ?: 0
    private val audioPolicy: AudioPolicy
        get() = serverEpoch?.audioPolicy ?: AudioPolicy.Default
    private val backfillBeforeBurstIndex: Long?
        get() = serverEpoch?.backfillBeforeBurstIndex

    private val settingsController = ChannelSettingsController(
        _state, addressStore, healthClient, audio::setPowerSaveTimeoutMinutes,
    )

    init {
        runtimeScope.launch {
            while (true) {
                synchronized(pttTransitionLock) { refreshDiagnosticPolicy() }
                diagnosticSession.pump()
                delay(200)
            }
        }
        runtimeScope.launch {
            while (true) {
                delay(SENDER_SCHEDULER_INTERVAL_MS)
                synchronized(pttTransitionLock) {
                    runSchedulerTick()
                }
            }
        }
    }

    fun setServerAddress(value: String) = settingsController.setServerAddress(value)

    fun setChannelCode(value: String) = settingsController.setChannelCode(value)

    fun setHeadsetSettings(value: HeadsetSettings): Boolean = settingsController.setHeadsetSettings(value)

    fun headsetChangePending(value: Boolean) = settingsController.headsetChangePending(value)
    fun headsetSetupSaved() = settingsController.headsetSetupSaved()
    fun inputRouteLost() = handleAudioCaptureFailure(AudioCaptureFailure.RouteUnavailable)

    fun isPttHeld(): Boolean = synchronized(pttTransitionLock) { ptt.physicalHeld() }

    fun playPttRejected(message: String = PTT_REJECTED_ERROR) {
        showPttNotice(PttNoticeKind.Rejected, message)
        audio.playIndicator(AudioIndicator.PttRejected)
    }

    fun reportError(target: UiErrorTarget, message: String) {
        diagnosticSession.record("error", mapOf("reason" to "unknown"))
        settingsController.reportError(target, message)
    }

    fun consumeUiError(id: Int) = settingsController.consumeUiError(id)

    fun consumePttNotice(id: Int) = _state.update {
        if (it.pttNotice?.id == id) it.copy(pttNotice = null) else it
    }

    private fun showPttNotice(kind: PttNoticeKind, message: String) = _state.update {
        it.copy(
            pttNotice = PttNotice(
                id = pttNoticeGeneration.incrementAndGet(),
                kind = kind,
                message = message,
            ),
        )
    }

    private fun clearQueuedPttNotice() = _state.update {
        if (it.pttNotice?.kind == PttNoticeKind.Queued) it.copy(pttNotice = null) else it
    }

    fun invalidateServerCheck() = settingsController.invalidateServerCheck()

    fun setPowerSaveTimeoutMinutes(value: String) = settingsController.setPowerSaveTimeoutMinutes(value)

    fun applyChannelCode(value: String): Boolean {
        val previousChannel = _state.value.currentChannel
        val channel = settingsController.applyChannelCode(value) ?: return false
        if (previousChannel != null && previousChannel != channel) {
            stopForConnectionLoss()
            connection.disconnect()
            startConnection(_state.value.serverAddress, channel, clearPttError = true)
        }
        return true
    }

    fun applySettings(
        serverAddress: String,
        powerSaveTimeoutMinutes: String,
    ): Boolean = synchronized(pttTransitionLock) {
        val previousAddress = _state.value.serverAddress
        val activeChannel = _state.value.currentChannel
        val settings = settingsController.applySettings(serverAddress, powerSaveTimeoutMinutes) ?: return false
        changeDiagnosticAddress(settings.address)
        if (activeChannel != null && previousAddress != settings.address) {
            stopForConnectionLoss()
            connection.disconnect()
            startConnection(settings.address, activeChannel, clearPttError = true)
        }
        refreshDiagnosticPolicy()
        true
    }

    fun pingServer(value: String = _state.value.serverAddress) = settingsController.pingServer(value)

    fun prepareConnection(echo: Boolean = false): Boolean =
        settingsController.validatedConnection(echo) != null

    fun connect(echo: Boolean = false) {
        diagnosticSession.record("user_action", mapOf("action" to "connect"))
        val config = settingsController.validatedConnection(echo) ?: return connectionAttemptFailed("invalid_settings")
        settingsController.persistConnection(config)
        startConnection(config.address, config.channel)
    }

    fun pttDown(pressedAtMs: Long = nowMs(), attempt: Int = beginPttAttempt("screen")): Boolean = synchronized(pttTransitionLock) {
        val attemptDeadline = pressedAtMs + PTT_ATTEMPT_TIMEOUT_MS
        DetailedTrace.emit(TraceEvent.Ptt) { TraceFacts(reason = TraceReason.Requested) }
        if (closing) return@synchronized false
        if (ptt.physicalHeld()) return@synchronized true
        diagnosticSession.voiceBusy(true)
        diagnosticSession.record("user_action", mapOf("action" to "ptt_press"))
        if (outgoing.hasPendingCompletion()) {
            ux("ptt", "unavailable", attempt)
            return@synchronized false
        }
        pttUxAttempt = attempt
        val config = settingsController.validatedConnection(echo = false) ?: run {
            playPttRejected("Fix the connection settings, then press PTT again.")
            ux("ptt", "displayed", attempt, "result" to "rejected", "reason" to "invalid_settings")
            pttUxAttempt = null
            return@synchronized false
        }
        settingsController.persistConnection(config)
        val snapshot = _state.value
        when {
            snapshot.currentChannel == config.channel &&
                snapshot.status in setOf(SessionStatus.Ready, SessionStatus.Receiving) -> {
                startPttRequest(attemptDeadline)
                true
            }
            snapshot.currentChannel == config.channel &&
                snapshot.status in setOf(SessionStatus.Connecting, SessionStatus.Reconnecting) -> {
                deferPttUntilConnected(attemptDeadline)
                true
            }
            snapshot.currentChannel == config.channel &&
                snapshot.status == SessionStatus.ConnectionError -> {
                deferPttUntilConnected(attemptDeadline)
                startConnection(config.address, config.channel, clearPttError = true)
                true
            }
            snapshot.currentChannel != config.channel -> {
                stopForConnectionLoss()
                if (snapshot.currentChannel != null) connection.disconnect()
                deferPttUntilConnected(attemptDeadline)
                startConnection(config.address, config.channel, clearPttError = true)
                true
            }
            else -> {
                startPttRequest(attemptDeadline)
                false
            }
        }
    }

    fun pttUp(reason: String = "released") = synchronized(pttTransitionLock) {
        DetailedTrace.emit(TraceEvent.Ptt) { TraceFacts(reason = TraceReason.Released) }
        diagnosticSession.record("user_action", mapOf("action" to "ptt_release"))
        val early = ptt.pendingPhysicalHold() || ptt.pendingRequestId() != null
        pttUxAttempt?.let { ux("ptt", if (early) "released_early" else "released", it, "reason" to reason) }
        if (early) pttUxAttempt = null
        if (ptt.pendingPhysicalHold()) {
            cancelPendingPtt()
            return@synchronized
        }
        val wasBusy = ptt.status == SessionStatus.Busy
        pttAttemptDeadlineMs = null
        val actions = ptt.release()
        if (wasBusy) _state.update { it.copy(pttError = null) }
        stopPttQueue(clearNotice = true)
        publishRuntimeState()
        perform(actions)
        audio.onPttReleased()
    }

    fun reconnect() {
        val channel = _state.value.currentChannel ?: return
        startConnection(_state.value.serverAddress, channel)
    }

    fun disconnect() = synchronized(pttTransitionLock) {
        cancelPendingPtt()
        stopForConnectionLoss(notifyInterruption = false)
        connection.disconnect()
        connectionPhase = ConnectionPhase.Stopped
        _state.update {
            ChannelUiState(
                serverAddress = it.serverAddress,
                channelCode = it.channelCode,
                frequencyChoices = it.frequencyChoices,
                powerSaveTimeoutMinutes = it.powerSaveTimeoutMinutes,
                headsetSettings = it.headsetSettings,
            )
        }
        publishRuntimeState()
    }

    fun debugReport(appVersion: String, androidVersion: String): String = synchronized(pttTransitionLock) {
        val snapshot = _state.value
        val channel = when (snapshot.currentChannel) {
            null -> "none"
            ECHO_CHANNEL -> ECHO_CHANNEL
            else -> "normal (redacted)"
        }
        val oldestUnacknowledgedAgeMs = if (outgoing.frameCount() == 0) {
            0
        } else {
            outgoing.oldestUnacknowledgedAgeMs(nowMs())
        }
        listOf(
            "ZenPTT $appVersion",
            "Android $androidVersion",
            "server=${snapshot.serverAddress}",
            "channel=$channel",
            "status=${snapshot.status.label}",
            "health=${snapshot.serverCheckStatus ?: "not checked"}",
            "connection=${snapshot.connectionDetail ?: "no error reported"}",
            "ptt_error=${snapshot.pttError ?: "none"}",
            "ptt_pending=${snapshot.pendingPtt}",
            "metrics=${diagnosticSummary()}",
            "recovery=horizon:${audioPolicy.audioLifetimeMs}ms," +
                "frames:${audioPolicy.recoveryFrames}," +
                "pong_timeout:${audioPolicy.pongTimeoutMs}ms,fifo_limit:${audioPolicy.receiveFifoFrames}," +
                "ack_cursor:${outgoing.lastAcknowledgedBurstId?.takeLast(6) ?: "none"}:" +
                "${outgoing.lastAcknowledgedNextSequence}," +
                "oldest_unacked:${oldestUnacknowledgedAgeMs}ms," +
                "retransmitted:${outgoing.retransmittedFrameCount}," +
                "receive_fifo:${incomingAudio.frameCount()}/${incomingAudio.maxFrameCount}",
            "power_save_timeout=${snapshot.powerSaveTimeoutMinutes}m",
        ).joinToString("\n")
    }

    override fun onCurrentConnection(isCurrent: () -> Boolean, callback: () -> Unit) = synchronized(pttTransitionLock) {
        if (isCurrent()) callback()
    }

    override fun onControl(event: ControlEvent): Unit = synchronized(pttTransitionLock) {
        if (closing) return@synchronized
        try { when (event) {
            is ControlEvent.Snapshot -> handleSnapshot(event.session)
            is ControlEvent.ResumeRejected -> {
                resumePhase = when (val phase = resumePhase) {
                    is ResumePhase.AwaitingSnapshot -> phase.copy(resetReliableState = true)
                    is ResumePhase.AwaitingBarriers -> ResumePhase.AwaitingSnapshot(
                        captureStopPending = phase.captureStopPending,
                        resetReliableState = true,
                    )
                    ResumePhase.None -> ResumePhase.AwaitingSnapshot(resetReliableState = true)
                }
            }
            is ControlEvent.ChannelState -> {
                val epoch = serverEpoch ?: return@synchronized
                if (event.revision < epoch.revision) return@synchronized
                serverEpoch = epoch.copy(revision = event.revision)
                val wasBusy = remoteFloorId != null
                remoteFloorId = remoteFloorId(event.floor)
                if (remoteFloorId != null) ptt.remoteStarted()
                else if (wasBusy && incomingAudio.isEmpty() && !incomingPlaybackInProgress()) ptt.remoteEnded()
                _state.update { it.copy(participantCount = event.participantCount.coerceAtMost(Int.MAX_VALUE.toLong()).toInt()) }
                publishRuntimeState()
            }
            is ControlEvent.PttGranted -> handlePttGranted(event)
            is ControlEvent.PttDenied -> handlePttDenied(event)
            is ControlEvent.UplinkAck -> {
                DetailedTrace.emit(TraceEvent.Ack) { TraceFacts(alias = alias(event.burstId), next = event.nextSequence, generation = socketGeneration) }
                outgoing.acknowledge(event.burstId, event.nextSequence, socketGeneration, nowMs(), event.leaseExpiresAtMs)
                updateUplinkQuality()
                updateDiagnostics()
            }
            is ControlEvent.AudioRejected -> {
                val rejection = outgoing.reject(event)
                if (event.reason == "server_busy" &&
                    outgoing.takeCapacityWarning(event.burstId)
                ) {
                    showPttNotice(PttNoticeKind.Warning, AUDIO_CAPACITY_ERROR)
                    audio.playIndicator(AudioIndicator.PttRejected)
                }
                if (event.reason == "payload_mismatch") {
                    failProtocolRecovery(
                        "Server reported conflicting audio payload for burst=${event.burstId.takeLast(6)} " +
                            "range=${event.firstSequence}-${event.nextSequence}",
                    )
                    return@synchronized
                }
                if (rejection != null) {
                    if (rejection.signalInterruption) audio.playIndicator(AudioIndicator.TransmissionInterrupted)
                    ptt.clearPhysicalHold()
                    perform(ptt.floorReleased(event.burstId))
                    publishRuntimeState()
                }
                flushSender()
            }
            is ControlEvent.BurstStarted -> {
                diagnosticSession.voiceBusy(true)
                diagnosticSession.record("playback_started")
                val wasEmpty = incomingAudio.isEmpty()
                if (!incomingAudio.start(event.burstId, event.burstIndex)) {
                    intakePaused = true
                    connection.pauseIntake()
                    pumpIncoming()
                    return@synchronized
                }
                val becameNonEmpty = wasEmpty && !incomingAudio.isEmpty()
                if (becameNonEmpty && isEchoChannel(_state.value.currentChannel)) {
                    perform(ptt.echoPlaybackStarted())
                } else if (becameNonEmpty) {
                    ptt.remoteStarted()
                }
                if (!incomingAudio.isEmpty()) startIncomingPlayback()
                publishRuntimeState()
                updateDiagnostics()
            }
            is ControlEvent.BurstReleased -> {
                if (remoteFloorId == event.burstId) remoteFloorId = null
                incomingAudio.released(event.burstId)
                pumpIncoming()
            }
            is ControlEvent.BurstGaps -> {
                if (incomingAudio.burstIndex(event.burstId) != event.burstIndex) return@synchronized
                incomingAudio.gaps(event.burstId, event.ranges)
                pumpIncoming()
            }
            is ControlEvent.BurstSealed -> {
                if (remoteFloorId == event.burstId) remoteFloorId = null
                if (incomingAudio.burstIndex(event.burstId) != event.burstIndex) return@synchronized
                incomingAudio.sealed(event.burstId, event.finalNextSequence, event.resolvedNextSequence)
                pumpIncoming()
            }
            is ControlEvent.ListenReset -> {
                DetailedTrace.emit(TraceEvent.Reset) { TraceFacts(alias = event.burstIndex, next = event.nextSequence) }
                val cursor = ListenCursor(event.burstIndex, event.nextSequence)
                incomingAudio.reset(cursor)
                connection.listen(event.burstIndex, event.nextSequence)
                pumpIncoming()
                updateDiagnostics()
            }
            is ControlEvent.PttEnded -> handlePttEnded(event)
            is ControlEvent.Pong -> {
                diagnostics.pongReceived(event.clientSendMs)
                updateUplinkQuality()
                updateDiagnostics()
            }
            is ControlEvent.Error -> {
                _state.update {
                    it.copy(connectionDetail = "Server error (${event.code}): ${event.message}".take(200))
                }
                updateDiagnostics()
                reportError(UiErrorTarget.General, event.message)
            }
        } } catch (_: IllegalArgumentException) {
            failProtocolRecovery("Server event conflicts with retained protocol state")
        } catch (_: IllegalStateException) {
            failProtocolRecovery("Server event violates the local operation boundary")
        }
    }

    override fun onAudio(message: ByteArray) {
        val callbackAtMs = nowMs()
        synchronized(pttTransitionLock) {
            if (intakePaused || closing) return@synchronized
            val envelope = runCatching {
                AudioFrameCodec.decode(message, MediaDirection.Downlink)
            }.getOrElse {
                return@synchronized
            }
            audio.onIncomingAudioActivity()
            val ingest = incomingAudio.ingest(envelope, callbackAtMs)
            DetailedTrace.emit(TraceEvent.Validation) { TraceFacts(alias = alias(envelope.burstId), first = envelope.firstSequence, count = envelope.opusPackets.size.toLong(), bytes = message.size.toLong(), inbound = true, accepted = ingest == IncomingIngestResult.Accepted) }
            when (ingest) {
            is IncomingIngestResult.Overflow -> {
                intakePaused = true
                connection.pauseIntake()
                pumpIncoming()
                return@synchronized
            }
            IncomingIngestResult.Rejected -> {
                val cursor = incomingAudio.listenCursor()
                connection.listen(cursor.burstIndex, cursor.nextSequence)
                return@synchronized
            }
            IncomingIngestResult.Accepted -> Unit
            }
            pumpIncoming()
            updateDiagnostics()
        }
    }

    private fun remoteFloorId(floor: FloorSnapshot?): String? =
        floor?.takeUnless { it.owned || isEchoChannel(_state.value.currentChannel) }?.burstId

    private fun handleSnapshot(session: SessionSnapshot) {
        expirePttAttempt(nowMs())
        val previousEpoch = serverEpoch
        val awaitingSnapshot = resumePhase as? ResumePhase.AwaitingSnapshot
        val resetReliableState =
            awaitingSnapshot?.resetReliableState == true ||
            (previousEpoch != null && previousEpoch.incarnationId != session.channelIncarnationId)
        val resuming = previousEpoch != null && !resetReliableState
        if (resuming || resetReliableState) clearFreshFrameWait()
        val interruptionIndicator = when {
            resetReliableState && ptt.localInterruptionNeeded() -> AudioIndicator.TransmissionInterrupted
            resetReliableState && ptt.localRequestActive() -> AudioIndicator.PttRejected
            else -> null
        }
        if (resetReliableState) {
            clearSenderState()
            incomingAudio.closeProtocol()
            pttAttemptDeadlineMs = null
            captureDeadlines = null
        }
        serverEpoch = ServerEpoch(
            incarnationId = session.channelIncarnationId,
            generation = session.generation.toLong(),
            revision = session.revision,
            audioPolicy = session.audioPolicy,
            backfillBeforeBurstIndex = session.nextBurstIndex.takeIf { resuming },
        )
        ptt.observeRequestSequence(session.lastRequestSeq)
        outgoing.configure(audioPolicy, socketGeneration, resuming)
        if (resuming) outgoing.restoreFloor(session.floor)
        incomingAudio.configure(audioPolicy)
        incomingAudio.initialize(session.channelIncarnationId, session.eligibleFromIndex)
        _state.update {
            it.copy(connectionDetail = null, participantCount = session.participantCount.coerceAtMost(Int.MAX_VALUE.toLong()).toInt())
        }
        deactivateAfterPlayback = false
        audio.setSessionActive(true)
        remoteFloorId = remoteFloorId(session.floor)
        val receiving = !isEchoChannel(_state.value.currentChannel) &&
            (!incomingAudio.isEmpty() || incomingPlaybackInProgress() || session.floor?.owned == false)
        connectionPhase = ConnectionPhase.Active
        connectionUxAttempt?.let { ux("connect", "connection_ready", it) }
        nextDiagnosticPolicyAt = 0
        refreshDiagnosticPolicy()
        if (resuming) {
            resumePhase = ResumePhase.AwaitingBarriers(
                floor = session.floor,
                captureStopPending = awaitingSnapshot?.captureStopPending == true,
            )
        } else {
            resumePhase = ResumePhase.None
            if (resetReliableState) stopPttQueue(clearNotice = true)
            val actions = if (resetReliableState) {
                ptt.resetAfterServerEpochLoss()
            } else {
                ptt.resumed(session.floor)
            }
            val resumedPtt = actions.any { it is PttAction.Request }
            if (resumedPtt) {
                stopPttQueue(clearNotice = true)
                audio.onPttActivity()
            }
            perform(actions) {
                if (interruptionIndicator != null) audio.playIndicator(interruptionIndicator)
            }
            if (receiving) ptt.remoteStarted()
        }
        publishRuntimeState()
        flushSender()
        if (!incomingAudio.isEmpty()) startIncomingPlayback()
        if (receiving) publishRuntimeState()
        if (resuming) advanceResume()
        val cursor = incomingAudio.listenCursor()
        connection.listen(cursor.burstIndex, cursor.nextSequence)
    }

    private fun handlePttGranted(event: ControlEvent.PttGranted) {
        DetailedTrace.emit(TraceEvent.Ptt) { TraceFacts(alias = alias(event.burstId), offset = event.clockOffsetMs, deadline = event.leaseExpiresAtMs, reason = TraceReason.Granted) }
        if (ptt.pendingRequestId() == event.requestId) {
            expirePttAttempt(nowMs())
            pttAttemptDeadlineMs = null
        }
        val grant = ptt.granted(event.requestId, event.burstId)
        if (!grant.recognized && outgoing.contains(event.burstId)) {
            outgoing.start(event.burstId, nowMs(), event)
            flushSender()
            return
        }
        if (!grant.recognized) return
        outgoing.start(event.burstId, nowMs(), event)
        val actions = grant.actions
        if (PttAction.GrantCapture in actions) {
            captureBurstId = event.burstId
            stopPttQueue(clearNotice = true)
            startBurstDurationDeadline(event.burstId)
            diagnostics.pttGranted()
            ux("ptt", "granted_floor", pttUxAttempt)
            pttUxAwaitingFirstFrame = pttUxAttempt != null
            _state.update { it.copy(connectionDetail = null, pttError = null) }
        }
        perform(actions)
        publishRuntimeState()
        updateDiagnostics()
    }

    private fun handlePttDenied(event: ControlEvent.PttDenied) {
        DetailedTrace.emit(TraceEvent.Ptt) { TraceFacts(reason = TraceReason.Denied) }
        if (ptt.pendingRequestId() == event.requestId) {
            expirePttAttempt(nowMs())
            pttAttemptDeadlineMs = null
        }
        val actions = ptt.denied(event.requestId, event.reason)
        if (actions.isEmpty()) return
        diagnostics.pttDenied(event.reason)
        ux("ptt", "displayed", pttUxAttempt, "result" to if (event.reason == "channel_busy") "busy" else "denied")
        pttUxAttempt = null
        val detail = when (event.reason) {
            "channel_busy" -> "PTT denied: channel busy"
            "server_busy" -> "PTT unavailable: server audio capacity is full"
            else -> "PTT denied: ${event.reason.take(80)}"
        }
        val message = if (event.reason == "channel_busy") "Channel busy" else detail
        _state.update { it.copy(connectionDetail = detail, pttError = message) }
        showPttNotice(
            PttNoticeKind.Rejected,
            if (event.reason == "channel_busy") {
                "Channel busy — release and press PTT again after the channel-free tone."
            } else {
                "$message — release and press PTT again."
            },
        )
        audio.onPttReleased()
        publishRuntimeState()
        perform(actions) { audio.playIndicator(AudioIndicator.PttRejected) }
    }

    private fun handlePttEnded(event: ControlEvent.PttEnded) {
        DetailedTrace.emit(TraceEvent.Result) { TraceFacts(alias = alias(event.burstId), next = event.finalNextSequence, time = event.releasedAtMs, deadline = event.drainUntilMs) }
        val pending = outgoing.pendingEnd(event.burstId) ?: return
        if (completionExpired(nowMs())) return
        clearFreshFrameWait()
        if (!outgoing.ended(event)) return
        val actions = ptt.floorReleased(event.burstId)
        perform(actions) {
            completeOutgoing(event.burstId, pending)
        }
    }

    private fun completeOutgoing(burstId: String, pending: OutgoingCompletionToken) {
        outgoing.takeRelease(burstId, pending)?.let { release ->
            if (release.interrupted) {
                if (release.signalInterruption) audio.playIndicator(AudioIndicator.TransmissionInterrupted)
                ptt.clearPhysicalHold()
            } else {
                audio.playIndicator(AudioIndicator.ChannelFree)
            }
            ptt.markLocalInterruptionSignaled()
        }
        val completion = outgoing.sealCompleted(burstId, pending) ?: return
        val event = completion.event
        val expectedFinal = completion.expectedFinal
        val finalMismatch = completion.finalMismatch
        val interrupted = completion.interrupted
        diagnosticSession.record("transmission_finished", buildMap {
            put("frames", expectedFinal.coerceAtLeast(0))
            put("result", if (interrupted || finalMismatch) "interrupted" else "accepted")
            diagnostics.lastRttMs?.let { put("rttMs", it.coerceAtLeast(0)) }
            diagnostics.lastPttGrantMs?.let { put("grantMs", it.coerceAtLeast(0)) }
        })
        ux("ptt", if (finalMismatch) "unconfirmed" else if (interrupted) "interrupted" else "confirmed", pttUxAttempt)
        pttUxAttempt = null
        if (finalMismatch) {
            val message = if (
                event.finalNextSequence != null &&
                event.finalNextSequence < expectedFinal
            ) {
                "Transmission ended before all captured audio was accepted."
            } else {
                "Transmission frame count could not be verified."
            }
            reportError(UiErrorTarget.General, message)
        } else if (interrupted) {
            reportError(UiErrorTarget.General, "Transmission was interrupted. Release and press PTT again.")
        }
        if (captureDeadlines?.burstId == burstId) captureDeadlines = null
        if (interrupted) ptt.clearPhysicalHold()
        updateUplinkQuality()
        val terminal = ptt.ended(burstId)
        if (terminal == null) {
            if (interrupted && !completion.interruptionSignaled) {
                audio.playIndicator(AudioIndicator.TransmissionInterrupted)
            }
            return
        }
        val terminalIndicator = terminal.indicator
        val restartAfterRecovery = terminal.actions.any { it is PttAction.Request }
        val indicator = when {
            restartAfterRecovery -> null
            interrupted -> AudioIndicator.TransmissionInterrupted.takeUnless { completion.interruptionSignaled }
            terminalIndicator == LocalTerminalIndicator.Suppress || completion.releaseSignaled -> null
            terminalIndicator == LocalTerminalIndicator.ChannelFree -> AudioIndicator.ChannelFree
            else -> null
        }
        perform(terminal.actions) {
            if (indicator != null) audio.playIndicator(indicator)
            if (restartAfterRecovery) publishRuntimeState()
        }
        publishRuntimeState()
    }

    private fun completionExpired(now: Long): Boolean {
        if (captureStops.values.any { now >= it }) {
            failRecovery("capture_stop_timeout", "Audio did not stop. Reconnect manually.")
            return true
        }
        if (outgoing.completionExpired(now)) {
            failRecovery("finalization_timeout", "Transmission completion was not confirmed. Reconnect manually.")
            return true
        }
        return false
    }

    override fun onReconnecting(attempt: Int) = synchronized(pttTransitionLock) {
        if (recoveryUxAttempt == null) {
            recoveryUxAttempt = diagnosticSession.nextAttempt()
            ux("recovery", "new_attempt", recoveryUxAttempt, "source" to "automatic")
        }
        DetailedTrace.emit(TraceEvent.Recovery) { TraceFacts(count = attempt.toLong()) }
        diagnosticSession.record("recovery_started", mapOf("retries" to attempt.coerceAtLeast(0)))
        connectionPhase = ConnectionPhase.Reconnecting
        clearFreshFrameWait()
        outgoing.beginReplay()
        beginPttTransportRecovery()
        resetLinkMetrics()
        _state.update {
            it.copy(
                participantCount = null,
                audioPathQuality = AudioPathQuality.Poor,
            )
        }
        publishRuntimeState()
    }

    override fun onConnectionError() = synchronized(pttTransitionLock) {
        if (connectionUxAttempt != null) connectionAttemptFailed("network")
        recoveryUxAttempt?.let { ux("recovery", "failed", it, "reason" to "network") }
        recoveryUxAttempt = null
        clearFreshFrameWait()
        outgoing.beginReplay()
        cancelPendingPtt(PENDING_CONNECTION_ERROR)
        beginPttTransportRecovery()
        connectionPhase = ConnectionPhase.Failed
        resetLinkMetrics()
        publishRuntimeState()
        reportError(UiErrorTarget.General, "Connection lost. Tap reconnect to retry.")
    }

    override fun onTerminalClose(code: Int) = synchronized(pttTransitionLock) {
        failRecovery("WebSocket closed: code=$code", "The server closed the session. Tap reconnect to retry.")
    }

    override fun onConnectionDiagnostic(detail: String) {
        _state.update { it.copy(connectionDetail = detail.lineSequence().first().take(200)) }
    }

    override fun onConnectionTrace(event: String, values: Map<String, Any>) {
        diagnosticSession.record(event, values)
    }

    override fun onConnectionDisconnected(detail: String) {
        _state.update {
            it.copy(
                participantCount = null,
                connectionDetail = detail.lineSequence().first().take(200),
            )
        }
    }

    override fun onAudioQueue(queueBytes: Long, limitExceeded: Boolean) {
        diagnostics.outgoingAudioQueue(queueBytes, limitExceeded)
        synchronized(pttTransitionLock) { updateUplinkQuality() }
        updateDiagnostics()
    }

    fun close() = synchronized(pttTransitionLock) {
        if (closing) return@synchronized
        closing = true
        cancelDiagnosticPolicy()
        diagnosticSession.pause()
        cancelPendingPtt()
        clearReliableAudioState()
        connection.disconnect()
        pumpIncoming()
        finishCloseIfDrained()
    }

    private fun finishCloseIfDrained() {
        if (closing && !resourcesClosed && incomingAudio.isEmpty() && audio.playbackBacklogEmpty() && playbackPhase == PlaybackPhase.Idle) {
            resourcesClosed = true
            audio.close { runCatching(onClosed) }
            runtimeScope.cancel()
        }
    }

    internal fun runSchedulerTickForTest() = synchronized(pttTransitionLock) {
        runSchedulerTick()
    }

    private fun runSchedulerTick() {
        if (closing) { pumpIncoming(); finishCloseIfDrained(); return }
        val now = nowMs()
        if (completionExpired(now)) return
        processDeadlines(now)
        flushSender()
        advanceResume()
        pumpIncoming()
        updateDiagnosticVoice()
    }

    private fun startConnection(
        address: String,
        channel: String,
        clearPttError: Boolean = false,
    ) = synchronized(pttTransitionLock) {
        changeDiagnosticAddress(address)
        if (serverEpoch != null && resumePhase == ResumePhase.None) {
            beginPttTransportRecovery()
        }
        connectionPhase = ConnectionPhase.Connecting
        resetLinkMetrics()
        _state.update {
            it.copy(
                currentChannel = channel,
                participantCount = null,
                linkMetrics = LinkMetrics(),
                connectionDetail = null,
                pttError = if (clearPttError) null else it.pttError,
            )
        }
        publishRuntimeState()
        connection.connect(address, channel, this)
    }

    private fun startPttRequest(attemptDeadline: Long) {
        diagnosticSession.voiceBusy(true)
        stopPttQueue(clearNotice = true)
        val press = ptt.press()
        diagnostics.pttPressed(press)
        if (!press.requestCreated) {
            val message = when (press.before) {
                SessionStatus.Receiving ->
                    "PTT unavailable while receiving — release and press PTT again."
                SessionStatus.PlayingEcho ->
                    "PTT unavailable while receiving ECHO — release and press PTT again."
                SessionStatus.Releasing ->
                    "The previous transmission is finishing — release and press PTT again."
                else -> PTT_REJECTED_ERROR
            }
            playPttRejected(message)
            ux("ptt", "displayed", pttUxAttempt, "result" to "unavailable")
            pttUxAttempt = null
            publishRuntimeState()
            return
        }
        pttAttemptDeadlineMs = attemptDeadline
        ux("ptt", "waiting", pttUxAttempt)
        audio.onPttActivity()
        _state.update {
            it.copy(
                pttError = null,
                pttNotice = null,
            )
        }
        publishRuntimeState()
        perform(press.actions)
    }

    private fun deferPttUntilConnected(attemptDeadline: Long) {
        ux("ptt", "waiting", pttUxAttempt, "reason" to "connecting")
        ptt.deferPress()
        pttAttemptDeadlineMs = attemptDeadline
        showPttNotice(PttNoticeKind.Queued, PTT_QUEUED_NOTICE)
        publishRuntimeState()
        audio.startQueuedCue()
    }

    private fun cancelPendingPtt(message: String? = null) = synchronized(pttTransitionLock) {
        val pending = ptt.pendingPhysicalHold()
        if (!pending || message == null) stopPttQueue(clearNotice = message == null)
        if (!pending) return@synchronized
        pttAttemptDeadlineMs = null
        ptt.release()
        publishRuntimeState()
        audio.onPttReleased()
        if (message != null) {
            _state.update { it.copy(pttError = message) }
            showPttNotice(PttNoticeKind.Rejected, message)
            audio.rejectQueuedCue()
        }
    }

    private fun stopPttQueue(clearNotice: Boolean) {
        audio.stopQueuedCue()
        if (clearNotice) clearQueuedPttNotice()
    }

    private fun perform(
        actions: List<PttAction>,
        onComplete: () -> Unit = {},
    ) {
        val action = actions.firstOrNull()
        if (action == null) {
            onComplete()
            return
        }
        if (action == PttAction.StopCapture) {
            val stoppingBurst = captureBurstId
            V5CaptureTrace.emit("coordinator_stop_requested") { mapOf("burst_id" to (stoppingBurst ?: "")) }
            val stopId = ++nextCaptureStop
            val lifecycle = audioLifecycleGeneration
            captureStops[stopId] = nowMs() + CAPTURE_STOP_TIMEOUT_MS
            audio.stopCapture {
                synchronized(pttTransitionLock) {
                    val deadline = captureStops[stopId] ?: return@synchronized
                    if (nowMs() >= deadline) { completionExpired(nowMs()); return@synchronized }
                    captureStops.remove(stopId)
                    if (audioLifecycleGeneration != lifecycle) return@synchronized
                    V5CaptureTrace.emit("coordinator_stop_complete") { mapOf("burst_id" to (stoppingBurst ?: "")) }
                    captureBurstId = null
                    perform(actions.drop(1), onComplete)
                }
            }
            return
        }
        if (perform(action)) {
            perform(actions.drop(1), onComplete)
        }
    }

    private fun perform(action: PttAction): Boolean =
        when (action) {
            is PttAction.Request -> {
                if (ptt.pendingRequestId() != action.requestId || expirePttAttempt(nowMs())) {
                    false
                } else {
                    diagnostics.pttRequested()
                    if (!connection.requestPtt(action.requestId)) {
                        handlePttRequestFailure(action.requestId, PTT_SEND_ERROR, reconnect = true)
                    }
                    true
                }
            }
            is PttAction.Cancel -> {
                val sent = connection.cancelPtt(action.requestId)
                ptt.controlSent()
                publishRuntimeState()
                if (!sent) {
                    _state.update { it.copy(pttError = PTT_RELEASE_ERROR) }
                    reportError(UiErrorTarget.General, PTT_RELEASE_ERROR)
                    if (_state.value.currentChannel != null) reconnect()
                    false
                } else true
            }
            is PttAction.Finish -> {
                val pending = outgoing.finish(
                    action.burstId, action.interrupted, nowMs(), audioPolicy.audioLifetimeMs,
                )
                if (captureDeadlines?.burstId == action.burstId) captureDeadlines = null
                if (action.interrupted) {
                    ptt.markLocalInterruptionSignaled()
                }
                pending?.let { completeOutgoing(action.burstId, it) }
                flushSender()
                true
            }
            PttAction.StartCapture -> {
                diagnostics.captureStarted()
                val lifecycle = ++audioLifecycleGeneration
                audio.setCapturePermit { synchronized(pttTransitionLock) {
                    lifecycle == audioLifecycleGeneration && captureBurstId?.let { outgoing.producerAllowed(it, nowMs()) } == true
                } }
                audio.start(
                    sender = { packet -> synchronized(pttTransitionLock) {
                        lifecycle == audioLifecycleGeneration && storeAndSendAudio(packet)
                    } },
                    onFailure = { failure -> synchronized(pttTransitionLock) {
                        if (lifecycle == audioLifecycleGeneration) handleAudioCaptureFailure(failure)
                    } },
                )
                true
            }
            PttAction.GrantCapture -> {
                audio.grantCapture()
                true
            }
            PttAction.StopCapture -> error("StopCapture must be sequenced asynchronously")
        }

    private fun storeAndSendAudio(packet: ByteArray): Boolean = synchronized(pttTransitionLock) {
        val burstId = captureBurstId ?: return@synchronized false
        val readyAtMs = nowMs()
        if (!outgoing.add(burstId, packet, readyAtMs)) {
            processDeadlines(readyAtMs)
            return@synchronized false
        }
        if (pttUxAwaitingFirstFrame) {
            ux("ptt", "capture_started", pttUxAttempt)
            pttUxAwaitingFirstFrame = false
        }
        updateUplinkQuality()
        // A frame admitted before stop may finish encoding while the producer drains.
        flushSender(forceFresh = captureStops.isNotEmpty())
        true
    }

    private fun clearFreshFrameWait() {
        freshFrameJob?.cancel()
        freshFrameJob = null
        freshFrameDeadlineMs = null
    }

    private fun waitingForFreshFrames(now: Long, firstReadyMs: Long): Boolean {
        val deadline = freshFrameDeadlineMs ?: (firstReadyMs + audioPolicy.groupWaitMs).also {
            freshFrameDeadlineMs = it
            val generation = socketGeneration
            freshFrameJob = runtimeScope.launch {
                delay((it - now).coerceAtLeast(0))
                synchronized(pttTransitionLock) {
                    if (freshFrameDeadlineMs == it && socketGeneration == generation) {
                        flushSender(forceFresh = true)
                    }
                }
            }
        }
        return now < deadline
    }

    private fun flushSender(forceFresh: Boolean = false): Boolean {
        val now = nowMs()
        if (completionExpired(now)) return false
        if (outgoing.hasTerminal()) return false
        outgoing.pendingSkips(now).forEach { skip ->
            DetailedTrace.emit(TraceEvent.Skip) { TraceFacts(alias = alias(skip.burstId), next = skip.nextSequence) }
            if (!connection.skipAudio(skip.burstId, skip.nextSequence)) return false
        }
        val selectedGeneration = socketGeneration
        val range = outgoing.nextRange(now, selectedGeneration)
        val waitForGroup = range != null && outgoing.needsFreshFrames(range) &&
            !forceFresh && waitingForFreshFrames(now, range.oldestCapturedAtMs)
        if (range != null && !waitForGroup) {
            DetailedTrace.emit(TraceEvent.Group) { TraceFacts(alias = alias(range.burstId), first = range.firstSequence, count = range.packets.size.toLong(), time = now) }
            val message = AudioFrameCodec.encode(
                NetworkAudioEnvelope(
                    MediaDirection.Uplink,
                    range.burstId,
                    range.firstSequence,
                    range.packets,
                    range.sourceTimestampsMs,
                ),
            )
            var publicAt = now
            val sent = connection.sendAudio(message) {
                publicAt = nowMs()
                socketGeneration == selectedGeneration && outgoing.rangeStillSendable(range, publicAt, selectedGeneration)
            }
            if (!sent) {
                updateUplinkQuality()
                return false
            }
            outgoing.markRangeSent(range, selectedGeneration, publicAt)
            clearFreshFrameWait()
            repeat(range.packets.size) { diagnostics.audioSent() }
        }
        outgoing.sendableEnds(nowMs(), socketGeneration).forEach { end ->
            val sent = connection.finishBurst(end.burstId, end.finalNextSequence)
            V5CaptureTrace.emit("burst_end_attempt") {
                mapOf("burst_id" to end.burstId, "final_next_sequence" to end.finalNextSequence,
                    "api_accepted" to sent, "socket_generation" to socketGeneration)
            }
            if (sent) {
                outgoing.markEndSent(end.burstId, socketGeneration, now)
            }
        }
        updateUplinkQuality()
        return !outgoing.hasPendingEnds(socketGeneration)
    }

    private fun pumpIncoming() {
        synchronized(pttTransitionLock) {
            if (playbackPumpJob?.isActive == true) return
            lateinit var work: Job
            work = runtimeScope.launch(start = CoroutineStart.LAZY) {
                try {
                    while (true) {
                        var waitingForCapacity = false
                        val keepRunning = synchronized(pttTransitionLock) {
                            val playbackQueuedFrames = audio.playbackQueuedFrames()
                            val continuePump = if (playbackQueuedFrames >= PLAYBACK_AHEAD_FRAMES) {
                                waitingForCapacity = true
                                true
                            } else when (val item = incomingAudio.poll(audio.playbackBacklogEmpty()).also {
                                publishReceiveQuality()
                            }) {
                                is IncomingPoll.Frame -> {
                                    if (audio.play(item.playbackKey, item.packet,
                                        consumed = { synchronized(pttTransitionLock) { item.custody.consumed() } },
                                        lost = { cause -> synchronized(pttTransitionLock) { item.custody.lost(cause) } },
                                    )) {
                                        check(incomingAudio.commit(item))
                                        clearPlaybackEnqueueBlocked()
                                        diagnostics.audioFrame(item.burstIndex, item.sequence)
                                        publishReceiveQuality()
                                        updateDiagnostics()
                                        true
                                    } else {
                                        reportPlaybackEnqueueBlocked()
                                        false
                                    }
                                }
                                is IncomingPoll.Loss -> {
                                    if (audio.playLoss(item.playbackKey, item.count)) {
                                        check(incomingAudio.commit(item))
                                        addPlaybackLoss(item.count)
                                        diagnostics.audioLoss(
                                            item.burstIndex,
                                            item.firstSequence,
                                            item.count,
                                        )
                                        publishReceiveQuality()
                                        updateDiagnostics()
                                        true
                                    } else {
                                        reportPlaybackEnqueueBlocked()
                                        false
                                    }
                                }
                                is IncomingPoll.BurstEnded -> {
                                    check(incomingAudio.commit(item))
                                    if (incomingAudio.isEmpty()) finishIncomingPlayback()
                                    true
                                }
                                IncomingPoll.Waiting -> {
                                    waitingForCapacity = !audio.playbackBacklogEmpty()
                                    if (waitingForCapacity) incomingAudio.sealedPlaybackPrefix()?.let(audio::drainPlaybackPrefix)
                                    waitingForCapacity
                                }
                                IncomingPoll.Empty -> {
                                    if (playbackPhase is PlaybackPhase.Active) finishIncomingPlayback()
                                    !incomingAudio.isEmpty()
                                }
                            }
                            if (!continuePump && playbackPumpJob === work) playbackPumpJob = null
                            continuePump
                        }
                        if (!keepRunning) break
                        if (waitingForCapacity) delay(PLAYBACK_CAPACITY_POLL_MS)
                    }
                } finally {
                    synchronized(pttTransitionLock) {
                        if (playbackPumpJob === work) playbackPumpJob = null
                    }
                }
            }
            playbackPumpJob = work
            work.start()
        }
    }

    private fun finishIncomingPlayback() {
        val active = playbackPhase as? PlaybackPhase.Active ?: return
        playbackPhase = PlaybackPhase.Draining(active.token, active.metrics)
        publishRuntimeState()
        fun released(successful: Boolean) {
            synchronized(pttTransitionLock) {
                val draining = playbackPhase as? PlaybackPhase.Draining ?: return@synchronized
                if (draining.token != active.token || !incomingAudio.isEmpty()) return@synchronized
                playbackPhase = PlaybackPhase.Idle
                DetailedTrace.emit(TraceEvent.Playback) { TraceFacts(accepted = successful,
                    reason = if (successful) TraceReason.Drained else TraceReason.Failed) }
                ux("playback", if (successful) "confirmed" else "interrupted")
                if (!successful) _state.update {
                    if (it.receiveFailure == null) it.copy(connectionDetail = "Playback ended without confirmed drain") else it
                }
                if (deactivateAfterPlayback) {
                    deactivateAfterPlayback = false
                    audio.setSessionActive(false)
                }
                finishCloseIfDrained()
                if (closing) return@synchronized
                if (remoteFloorId == null) ptt.remoteEnded()
                publishRuntimeState()
                if (successful) audio.playIndicator(AudioIndicator.ChannelFree)
            }
        }
        audio.incomingTransmissionEnded({ released(true) }, { released(false) })
    }

    private fun failProtocolRecovery(detail: String) =
        failRecovery(detail, "Audio protocol conflict. Reconnect manually.")

    private fun failRecovery(detail: String, message: String) {
        stopForConnectionLoss(notifyInterruption = true)
        connection.disconnect()
        connectionPhase = ConnectionPhase.Failed
        _state.update { it.copy(connectionDetail = detail) }
        publishRuntimeState()
        reportError(UiErrorTarget.General, message)
    }

    private fun clearReliableAudioState() {
        clearFreshFrameWait()
        clearSenderState()
        incomingAudio.clear()
        pumpIncoming()
        resumePhase = ResumePhase.None
        serverEpoch = null
        captureDeadlines = null
        _state.update { it.copy(audioPathQuality = AudioPathQuality.Good) }
        updateDiagnostics()
    }

    private fun clearSenderState() {
        outgoing.clear()
        captureStops.clear()
        captureBurstId = null
        audioLifecycleGeneration += 1
        audio.stopCapture()
    }

    private fun startIncomingPlayback() {
        if (playbackPhase is PlaybackPhase.Active) return
        nextPlaybackToken += 1
        playbackPhase = PlaybackPhase.Active(nextPlaybackToken, PlaybackMetrics())
        publishReceiveQuality()
        audio.incomingTransmissionStarted()
    }

    private fun incomingPlaybackInProgress(): Boolean =
        playbackPhase !is PlaybackPhase.Idle

    private fun reportPlaybackEnqueueBlocked() {
        val active = playbackPhase as? PlaybackPhase.Active ?: return
        if (active.metrics.enqueueBlocked) return
        playbackPhase = active.copy(
            metrics = active.metrics.copy(enqueueBlocked = true, wasBlocked = true),
        )
        publishReceiveQuality()
    }

    private fun clearPlaybackEnqueueBlocked() {
        val active = playbackPhase as? PlaybackPhase.Active ?: return
        playbackPhase = active.copy(metrics = active.metrics.copy(enqueueBlocked = false))
    }

    private fun addPlaybackLoss(count: Int) {
        val active = playbackPhase as? PlaybackPhase.Active ?: return
        playbackPhase = active.copy(
            metrics = active.metrics.copy(
                enqueueBlocked = false,
                lostFrames = active.metrics.lostFrames + count,
            ),
        )
    }

    private fun advanceResume() {
        val phase = resumePhase as? ResumePhase.AwaitingBarriers ?: return
        if (phase.captureStopPending) return
        if (outgoing.hasPendingEnds(socketGeneration)) return
        expirePttAttempt(nowMs())
        resumePhase = ResumePhase.None
        val floor = phase.floor
        val receiving = !isEchoChannel(_state.value.currentChannel) &&
            (!incomingAudio.isEmpty() || incomingPlaybackInProgress() || floor?.owned == false)
        val actions = ptt.resumed(floor)
        val resumedPtt = actions.any { it is PttAction.Request }
        if (resumedPtt) {
            stopPttQueue(clearNotice = true)
            audio.onPttActivity()
        }
        if (receiving) ptt.remoteStarted()
        publishRuntimeState()
        perform(actions)
    }

    private fun beginPttTransportRecovery() {
        val previous = resumePhase as? ResumePhase.AwaitingSnapshot
        val recoveryActions = ptt.connectionLost()
        resumePhase = ResumePhase.AwaitingSnapshot(
            captureStopPending = previous?.captureStopPending == true ||
                PttAction.StopCapture in recoveryActions,
            resetReliableState = previous?.resetReliableState == true,
        )
        if (recoveryActions.isEmpty()) return
        perform(recoveryActions) {
            synchronized(pttTransitionLock) {
                resumePhase = when (val phase = resumePhase) {
                    is ResumePhase.AwaitingSnapshot -> phase.copy(captureStopPending = false)
                    is ResumePhase.AwaitingBarriers -> phase.copy(captureStopPending = false)
                    ResumePhase.None -> ResumePhase.None
                }
                advanceResume()
            }
        }
    }

    private fun startBurstDurationDeadline(burstId: String) {
        val remainingMs = outgoing.remainingBurstDurationMs(burstId, nowMs()) ?: return
        captureDeadlines = CaptureDeadlines(
            burstId = burstId,
            burstExpiresAtMs = nowMs() + remainingMs,
        )
    }

    private fun expirePttAttempt(now: Long): Boolean {
        val deadline = pttAttemptDeadlineMs ?: return false
        if (now < deadline) return false
        pttAttemptDeadlineMs = null
        if (ptt.pendingPhysicalHold()) {
            ux("ptt", "displayed", pttUxAttempt, "result" to "timeout")
            pttUxAttempt = null
            cancelPendingPtt(PTT_QUEUE_TIMEOUT_ERROR)
        } else {
            ptt.pendingRequestId()?.let { handlePttRequestFailure(it, PTT_TIMEOUT_ERROR) }
        }
        return true
    }

    private fun processDeadlines(now: Long) {
        expirePttAttempt(now)
        val deadlines = captureDeadlines ?: return
        if (ptt.activeBurstId() != deadlines.burstId) {
            captureDeadlines = null
            return
        }
        if (now <= deadlines.burstExpiresAtMs && outgoing.producerAllowed(deadlines.burstId, now)) return
        captureDeadlines = null
        val failure = ptt.durationExpired()
        perform(failure.actions) {
            audio.playIndicator(AudioIndicator.TransmissionInterrupted)
        }
        publishRuntimeState()
        updateDiagnostics()
    }

    private fun currentUplinkQuality(): AudioPathQuality {
        val ageMs = outgoing.oldestUnacknowledgedAgeMs(nowMs())
        return when {
            ageMs >= audioPolicy.poorAgeMs -> AudioPathQuality.Poor
            ageMs >= audioPolicy.fairAgeMs -> AudioPathQuality.Fair
            else -> AudioPathQuality.Good
        }
    }

    private fun updateUplinkQuality() {
        if (_state.value.status !in DOWNLINK_STATUSES) {
            _state.update { it.copy(audioPathQuality = currentUplinkQuality()) }
        }
    }

    private fun handlePttRequestFailure(requestId: String, message: String, reconnect: Boolean = false) {
        val actions = ptt.requestFailed(requestId)
        if (actions.isEmpty()) return
        ux("ptt", "displayed", pttUxAttempt, "result" to if (message == PTT_TIMEOUT_ERROR) "timeout" else "failed")
        pttUxAttempt = null
        pttAttemptDeadlineMs = null
        stopPttQueue(clearNotice = false)
        _state.update { it.copy(pttError = message) }
        showPttNotice(
            PttNoticeKind.Rejected,
            if ("press PTT again" in message) message
            else "$message Release and press PTT again.",
        )
        publishRuntimeState()
        audio.onPttReleased()
        perform(actions) {
            audio.playIndicator(AudioIndicator.PttRejected) {
                if (reconnect && _state.value.currentChannel != null &&
                    _state.value.status != SessionStatus.Connecting
                ) {
                    reconnect()
                }
            }
        }
    }

    private fun handleAudioCaptureFailure(failure: AudioCaptureFailure) =
        synchronized(pttTransitionLock) {
            val result = ptt.localAudioFailed()
            if (result.actions.isEmpty()) return@synchronized
            ux("ptt", "displayed", pttUxAttempt, "result" to "failed",
                "reason" to if (failure == AudioCaptureFailure.RouteUnavailable) "route_lost" else "microphone")
            val message = "Audio unavailable: ${failure.name} — release and press PTT again."
            _state.update { it.copy(pttError = message) }
            if (!result.wasTransmitting) showPttNotice(PttNoticeKind.Rejected, message)
            publishRuntimeState()
            audio.onPttReleased()
            perform(result.actions) {
                audio.playIndicator(
                    if (result.wasTransmitting) AudioIndicator.TransmissionInterrupted
                    else AudioIndicator.PttRejected,
                )
            }
        }

    private fun stopForConnectionLoss(
        notifyInterruption: Boolean = false,
    ) = synchronized(pttTransitionLock) {
        stopPttQueue(clearNotice = true)
        _state.update { it.copy(participantCount = null) }
        pttAttemptDeadlineMs = null
        val failureIndicator = when {
            !notifyInterruption -> null
            ptt.localInterruptionNeeded() -> AudioIndicator.TransmissionInterrupted
            ptt.status == SessionStatus.Requesting -> AudioIndicator.PttRejected
            else -> null
        }
        ptt.ready()
        connectionPhase = ConnectionPhase.Stopped
        clearReliableAudioState()
        val lifecycle = audioLifecycleGeneration
        val deactivateRoute = {
            synchronized(pttTransitionLock) {
                if (lifecycle == audioLifecycleGeneration && connectionPhase in setOf(ConnectionPhase.Stopped, ConnectionPhase.Failed)) {
                    if (incomingAudio.isEmpty() && audio.playbackBacklogEmpty() && playbackPhase == PlaybackPhase.Idle) {
                        audio.setSessionActive(false)
                    } else deactivateAfterPlayback = true
                }
            }
        }
        if (failureIndicator != null) {
            audio.playIndicator(failureIndicator) {
                deactivateRoute()
            }
        } else {
            deactivateRoute()
        }
    }

    private fun publishRuntimeState() {
        val previous = _state.value
        val status = when (connectionPhase) {
            ConnectionPhase.Stopped -> SessionStatus.Connecting
            ConnectionPhase.Connecting -> SessionStatus.Connecting
            ConnectionPhase.Active -> ptt.status
            ConnectionPhase.Reconnecting -> SessionStatus.Reconnecting
            ConnectionPhase.Failed -> SessionStatus.ConnectionError
        }
        val effectiveStatus = status
        val playbackActive = incomingPlaybackInProgress()
        _state.update {
            val quality = when (effectiveStatus) {
                SessionStatus.Requesting,
                SessionStatus.Transmitting,
                SessionStatus.Releasing,
                -> currentUplinkQuality()
                SessionStatus.Receiving,
                SessionStatus.PlayingEcho,
                -> currentReceiveQuality()
                else -> it.audioPathQuality
            }
            it.copy(
                status = effectiveStatus,
                pendingPtt = ptt.pendingPhysicalHold(),
                audioPathQuality = quality,
                playbackActive = playbackActive,
                playbackInterruptible = false,
            )
        }
        updateDiagnosticVoice()
        if (previous.status != _state.value.status) recordDiagnosticState()
        if (effectiveStatus == SessionStatus.Ready || effectiveStatus == SessionStatus.Receiving) {
            connectionUxAttempt?.let { ux("connect", "ready", it) }
            connectionUxAttempt = null
            recoveryUxAttempt?.let { ux("recovery", "ready", it) }
            recoveryUxAttempt = null
        }
        if (previous.playbackActive && !playbackActive) diagnosticSession.record("playback_finished",
            mapOf("lostFrames" to (diagnostics.recentSequenceGaps ?: 0L)))
        if (previous.status != SessionStatus.Transmitting && effectiveStatus == SessionStatus.Transmitting) {
            diagnosticSession.record("transmission_started", diagnostics.lastPttGrantMs?.let {
                mapOf("grantMs" to it.coerceAtLeast(0))
            } ?: emptyMap())
        }
    }

    private fun updateDiagnosticVoice() {
        diagnosticSession.voiceBusy(ptt.localRequestActive() || ptt.pendingPhysicalHold()
            || captureBurstId != null || captureStops.isNotEmpty() || outgoing.hasPendingCompletion()
            || outgoing.frameCount() > 0 || !incomingAudio.isEmpty() || incomingPlaybackInProgress()
            || !audio.playbackBacklogEmpty()
            || _state.value.status in setOf(SessionStatus.Receiving, SessionStatus.PlayingEcho, SessionStatus.Busy))
    }

    private fun recordDiagnosticState() {
        val code = when (_state.value.status) {
            SessionStatus.Connecting -> "connecting"
            SessionStatus.Ready -> "connected"
            SessionStatus.Requesting -> "requesting"
            SessionStatus.Transmitting -> "transmitting"
            SessionStatus.Releasing -> "ending"
            SessionStatus.Reconnecting -> "reconnecting"
            SessionStatus.ConnectionError -> "error"
            SessionStatus.Busy -> "busy"
            else -> "ready"
        }
        diagnosticSession.record("state_changed", mapOf("state" to code, "receiving" to _state.value.playbackActive))
    }

    private fun publishReceiveQuality() {
        if (_state.value.status !in DOWNLINK_STATUSES) return
        _state.update { it.copy(audioPathQuality = currentReceiveQuality()) }
    }

    private fun currentReceiveQuality(): AudioPathQuality = receiveAudioPathQuality(
        lostFrames = playbackPhase.metrics().lostFrames,
        playbackBlocked = playbackPhase.metrics().wasBlocked,
    )

    private fun resetLinkMetrics() {
        diagnostics.resetLinkMetrics()
        updateDiagnostics()
    }

    private fun diagnosticSummary(): String =
        diagnostics.reliabilitySummary() +
            " | H ${audioPolicy.audioLifetimeMs}ms" +
            " | Unacked ${outgoing.frameCount()}" +
            " | Rx ${incomingAudio.frameCount()}/${incomingAudio.maxFrameCount}" +
            " | Buffer ${RECEIVE_BUFFER_TARGET_MS}ms"

    private fun updateDiagnostics() = _state.update {
        it.copy(linkMetrics = diagnostics.linkMetrics())
    }

    private companion object {
        const val PTT_ATTEMPT_TIMEOUT_MS = 5_000L
        const val AUDIO_CAPACITY_ERROR = "Server audio capacity is full."
        const val PTT_QUEUED_NOTICE = "PTT queued — keep holding and wait for the grant tone."
        const val PTT_QUEUE_TIMEOUT_ERROR =
            "Connection unavailable — release and press PTT again."
        const val PTT_REJECTED_ERROR = "PTT unavailable — release and press PTT again."
        const val PTT_TIMEOUT_ERROR = "PTT request timed out — release and press PTT again."
        const val PTT_SEND_ERROR = "Unable to send PTT request. Reconnecting."
        const val PTT_RELEASE_ERROR = "Unable to release PTT. Reconnecting."
        const val PENDING_CONNECTION_ERROR =
            "Unable to connect — release and press PTT again."
        const val SENDER_SCHEDULER_INTERVAL_MS = 40L
        const val CAPTURE_STOP_TIMEOUT_MS = 1_000L
        const val PLAYBACK_AHEAD_FRAMES = 5
        const val PLAYBACK_CAPACITY_POLL_MS = 5L
        val DOWNLINK_STATUSES = setOf(SessionStatus.Receiving, SessionStatus.PlayingEcho)
    }
}

private data class PlaybackMetrics(
    val lostFrames: Long = 0,
    val enqueueBlocked: Boolean = false,
    val wasBlocked: Boolean = false,
)

private enum class ConnectionPhase { Stopped, Connecting, Active, Reconnecting, Failed }

private data class ServerEpoch(
    val incarnationId: String,
    val generation: Long,
    val revision: Long,
    val audioPolicy: AudioPolicy,
    val backfillBeforeBurstIndex: Long?,
)

private sealed interface ResumePhase {
    data object None : ResumePhase
    data class AwaitingSnapshot(
        val captureStopPending: Boolean = false,
        val resetReliableState: Boolean = false,
    ) : ResumePhase
    data class AwaitingBarriers(
        val floor: FloorSnapshot?,
        val captureStopPending: Boolean,
    ) : ResumePhase
}

private data class CaptureDeadlines(
    val burstId: String,
    val burstExpiresAtMs: Long,
)

private sealed interface PlaybackPhase {
    data object Idle : PlaybackPhase
    data class Active(val token: Long, val metrics: PlaybackMetrics) : PlaybackPhase
    data class Draining(val token: Long, val metrics: PlaybackMetrics) : PlaybackPhase
}

private fun PlaybackPhase.metrics(): PlaybackMetrics = when (this) {
    PlaybackPhase.Idle -> PlaybackMetrics()
    is PlaybackPhase.Active -> metrics
    is PlaybackPhase.Draining -> metrics
}

internal fun receiveAudioPathQuality(
    lostFrames: Long,
    playbackBlocked: Boolean,
): AudioPathQuality = when {
    playbackBlocked || lostFrames > 3 -> AudioPathQuality.Poor
    lostFrames > 0 -> AudioPathQuality.Fair
    else -> AudioPathQuality.Good
}
