// Checks coordination of settings, PTT, transport recovery, audio custody, and UI state.
// Uses fake collaborators to cover stale callbacks, exact deadlines, and terminal ordering.
package app.zenptt

import app.zenptt.headset.*

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import java.io.IOException
import java.util.Collections
import java.util.concurrent.atomic.AtomicInteger
import org.junit.Test
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject

@OptIn(ExperimentalCoroutinesApi::class)
class ChannelViewModelTest {
    @Test
    fun serverPolicyRenewsExpiresAndDiscardsResponsesFromPreviousAddress() {
        val requests = ArrayDeque<Pair<String, (DiagnosticPolicy?) -> Unit>>()
        var cancellations = 0
        var uploadCancellations = 0
        val policy = DiagnosticPolicyClient { address, completed ->
            requests.addLast(address to completed)
            val cancel: () -> Unit = { cancellations++ }
            cancel
        }
        val model = ChannelViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS), FakeConnection(),
            diagnostics = Diagnostics { scheduler.currentTime },
            nowMs = { scheduler.currentTime },
            diagnosticPolicyClient = policy,
            diagnosticUploader = DiagnosticBatchUploader { _, _, _ ->
                val cancel: () -> Unit = { uploadCancellations++ }
                cancel
            },
            runtimeContext = StandardTestDispatcher(scheduler),
        )
        try {
            scheduler.runCurrent()
            val initial = requests.removeFirst()
            assertEquals(DEFAULT_SERVER_ADDRESS, initial.first)
            assertFalse(model.diagnosticsState.value.diagnosticsEnabled)
            initial.second(DiagnosticPolicy(true, null))
            assertTrue(model.diagnosticsState.value.diagnosticsEnabled)
            val sessionId = Json.parseToJsonElement(model.diagnosticSnapshot()).jsonObject["sessionId"]
            scheduler.advanceTimeBy(20_000)
            scheduler.runCurrent()
            requests.removeFirst().second(DiagnosticPolicy(true, null))
            assertEquals(sessionId, Json.parseToJsonElement(model.diagnosticSnapshot()).jsonObject["sessionId"])
            repeat(4) {
                scheduler.advanceTimeBy(20_000)
                scheduler.runCurrent()
                requests.removeFirst().second(null)
            }
            scheduler.advanceTimeBy(9_999)
            assertTrue(model.diagnosticsState.value.diagnosticsEnabled)
            scheduler.advanceTimeBy(1)
            scheduler.runCurrent()
            assertFalse(model.diagnosticsState.value.diagnosticsEnabled)
            assertFalse(model.diagnosticsState.value.diagnosticsPending)
            assertEquals(1, uploadCancellations)

            scheduler.advanceTimeBy(10_000)
            scheduler.runCurrent()
            val stale = requests.removeFirst()
            val nextAddress = "wss://another.example"
            assertTrue(model.applySettings(nextAddress, "10"))
            assertEquals(1, cancellations)
            val next = requests.removeFirst()
            assertEquals(nextAddress, next.first)
            stale.second(DiagnosticPolicy(true, null))
            assertFalse(model.diagnosticsState.value.diagnosticsEnabled)
            next.second(DiagnosticPolicy(true, null))
            assertTrue(model.diagnosticsState.value.diagnosticsEnabled)
            scheduler.advanceTimeBy(20_000)
            scheduler.runCurrent()
            requests.removeFirst().second(DiagnosticPolicy(false, null))
            assertFalse(model.diagnosticsState.value.diagnosticsEnabled)
            assertFalse(model.diagnosticsState.value.diagnosticsPending)
        } finally {
            model.close()
            scheduler.runCurrent()
        }
    }

    @Test fun sealedShortPrefixRequestsDeviceDrainBeforeReturningCustody() {
        val pending = ArrayDeque<() -> Unit>()
        val accepted = mutableListOf<String>()
        val prefixes = mutableSetOf<String>()
        val ended = mutableListOf<() -> Unit>()
        val audio = object : AudioGate {
            override fun start(sender: (ByteArray) -> Boolean) = Unit
            override fun stop(onStopped: () -> Unit) = onStopped()
            override fun play(burstId: String, message: ByteArray) = false
            override fun play(burstId: String, message: ByteArray, consumed: () -> Unit, lost: (String) -> Unit): Boolean {
                accepted += burstId; pending.addLast(consumed); return true
            }
            override fun playbackQueuedFrames() = pending.size
            override fun drainPlaybackPrefix(burstId: String) { prefixes += burstId }
            override fun incomingTransmissionEnded(onPlaybackDrained: () -> Unit) { ended += onPlaybackDrained }
        }
        val model = makeViewModel(FakeStore(DEFAULT_SERVER_ADDRESS), FakeConnection(), audio)
        try {
            model.setChannelCode("ROOM1"); model.connect(); model.onControl(testSnapshot("ROOM1", 2))
            model.onControl(ControlEvent.BurstStarted(OLD_BURST, 0))
            model.onAudio(downlinkPackets(OLD_BURST, 0, 2))
            model.onControl(testSealed(OLD_BURST, 0, 2, "complete"))
            scheduler.advanceTimeBy(30); scheduler.runCurrent()
            assertEquals(2, accepted.size)
            assertEquals(setOf(accepted.first()), prefixes)
            assertEquals("A drain request must not return device custody", 2, pending.size)
            assertTrue(ended.isEmpty())
            while (pending.isNotEmpty()) pending.removeFirst().invoke()
            scheduler.advanceTimeBy(30); scheduler.runCurrent()
            assertEquals(1, ended.size)
            ended.single().invoke()
        } finally {
            while (pending.isNotEmpty()) pending.removeFirst().invoke()
            model.close(); scheduler.runCurrent()
        }
    }

    @Test
    fun diagnosticsSettingsDoNotInvalidateVoiceUiState() {
        val model = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS), FakeConnection(),
            diagnosticUploader = DiagnosticBatchUploader { _, _, _ ->
                val cancel: () -> Unit = {}; cancel
            },
        )
        try {
            val before = model.state.value
            model.detailedTraceChanged(TraceStatus(enabled = true))
            assertTrue(model.diagnosticsState.value.detailedTraceEnabled)
            assertEquals("Recording locally", model.diagnosticsState.value.detailedTraceStatus)
            assertSame("trace settings invalidated voice UI state", before, model.state.value)
            model.setDiagnosticsEnabled(true)
            assertSame("support settings invalidated voice UI state", before, model.state.value)
            assertTrue(model.diagnosticsState.value.diagnosticsEnabled)
            assertTrue(model.diagnosticsState.value.diagnosticsPending)
            model.detailedTraceChanged(TraceStatus(closed = true))
            model.setDiagnosticsEnabled(false)
            assertSame("diagnostic closure invalidated voice UI state", before, model.state.value)
            assertFalse(model.diagnosticsState.value.detailedTraceEnabled)
            assertEquals("Closed local trace", model.diagnosticsState.value.detailedTraceStatus)
            assertFalse(model.diagnosticsState.value.diagnosticsEnabled)
            assertFalse(model.diagnosticsState.value.diagnosticsPending)
        } finally {
            model.close()
            scheduler.runCurrent()
        }
    }

    @Test
    fun queueTelemetryDoesNotInvalidateUiButSupportReportRemainsFresh() {
        var now = 0L
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS), FakeConnection(),
            diagnostics = Diagnostics { now }, nowMs = { now },
        )
        try {
            val before = viewModel.state.value
            repeat(100) { viewModel.onAudioQueue((it + 1).toLong(), false) }
            assertSame("queue telemetry invalidated functional UI state", before, viewModel.state.value)
            assertTrue(viewModel.debugReport("test", "test").contains("Queue 100B/0"))
            viewModel.onAudioQueue(200, true)
            assertSame("backlog telemetry invalidated functional UI state", before, viewModel.state.value)
            assertTrue(viewModel.debugReport("test", "test").contains("Queue 200B/1"))
            now = 40
            viewModel.onControl(ControlEvent.Pong(1, 0, 0, 0))
            assertEquals(40L, viewModel.state.value.linkMetrics.rttMs)
            val report = viewModel.debugReport("test", "test")
            assertTrue(report.contains("RTT 40ms"))
            assertTrue(report.contains("Gaps 0"))
            assertTrue(report.contains("Queue 200B/1"))
        } finally {
            viewModel.close()
            scheduler.runCurrent()
        }
    }

    @Test fun queuedPlaybackKeepsEmptyAndFollowingBurstsInOneGenerationUntilConsumption() {
        val pending = ArrayDeque<() -> Unit>()
        val accepted = mutableListOf<String>()
        val drains = mutableListOf<() -> Unit>()
        var starts = 0
        val audio = object : AudioGate {
            override fun start(sender: (ByteArray) -> Boolean) = Unit
            override fun stop(onStopped: () -> Unit) = onStopped()
            override fun play(burstId: String, message: ByteArray) = false
            override fun play(burstId: String, message: ByteArray, consumed: () -> Unit, lost: (String) -> Unit): Boolean {
                accepted += burstId.substringAfterLast('/')
                pending.addLast(consumed)
                return true
            }
            override fun playbackQueuedFrames() = pending.size
            override fun incomingTransmissionStarted() { starts++ }
            override fun incomingTransmissionEnded(onPlaybackDrained: () -> Unit) { drains += onPlaybackDrained }
        }
        val model = makeViewModel(FakeStore(DEFAULT_SERVER_ADDRESS), FakeConnection(), audio)
        try {
            model.setChannelCode("ROOM1"); model.connect(); model.onControl(testSnapshot("ROOM1", 2))
            model.onControl(ControlEvent.BurstStarted(OLD_BURST, 0))
            model.onAudio(downlinkPackets(OLD_BURST, 0, 5))
            model.onControl(testSealed(OLD_BURST, 0, 5, "complete"))
            scheduler.runCurrent()
            assertEquals(5, pending.size)
            assertTrue(drains.isEmpty())
            val empty = "33333333-3333-4333-8333-333333333333"
            model.onControl(ControlEvent.BurstStarted(empty, 1)); model.onControl(testSealed(empty, 1, 0, "complete"))
            model.onControl(ControlEvent.BurstStarted(NEW_BURST, 2))
            model.onAudio(downlinkPackets(NEW_BURST, 0, 2)); model.onControl(testSealed(NEW_BURST, 2, 2, "complete"))
            repeat(5) { pending.removeFirst().invoke() }
            scheduler.advanceTimeBy(20); scheduler.runCurrent()
            assertEquals(List(5) { OLD_BURST } + List(2) { NEW_BURST }, accepted)
            assertEquals(1, starts)
            assertTrue(drains.isEmpty())
            repeat(2) { pending.removeFirst().invoke() }
            scheduler.advanceTimeBy(20); scheduler.runCurrent()
            assertEquals(1, drains.size)
            drains.single().invoke()
        } finally { model.close(); scheduler.runCurrent() }
    }

    @Test fun failedPlaybackDrainRetainsLossAndAllowsCloseWithoutChannelFreeCue() {
        var queued = 0
        var failed: (() -> Unit)? = null
        var lose: ((String) -> Unit)? = null
        var closed = 0
        val indicators = mutableListOf<AudioIndicator>()
        val audio = object : AudioGate {
            override fun start(sender: (ByteArray) -> Boolean) = Unit
            override fun stop(onStopped: () -> Unit) = onStopped()
            override fun play(burstId: String, message: ByteArray) = false
            override fun play(burstId: String, message: ByteArray, consumed: () -> Unit, lost: (String) -> Unit): Boolean {
                queued++; lose = lost; return true
            }
            override fun playbackQueuedFrames() = queued
            override fun incomingTransmissionEnded(onPlaybackDrained: () -> Unit, onPlaybackFailed: () -> Unit) {
                failed = onPlaybackFailed
            }
            override fun playIndicator(indicator: AudioIndicator, onComplete: () -> Unit) {
                indicators += indicator; onComplete()
            }
            override fun close(onClosed: () -> Unit) { closed++; onClosed() }
        }
        val model = makeViewModel(FakeStore(DEFAULT_SERVER_ADDRESS), FakeConnection(), audio)
        try {
            model.setChannelCode("ROOM1"); model.connect(); model.onControl(testSnapshot("ROOM1", 2))
            model.onControl(ControlEvent.BurstStarted(OLD_BURST, 0))
            model.onAudio(downlink(OLD_BURST, 0, 7))
            model.onControl(testSealed(OLD_BURST, 0, 1, "complete"))
            awaitCondition { lose != null }
            queued = 0; requireNotNull(lose).invoke("rendering_failure")
            awaitCondition { failed != null }
            indicators.clear()
            requireNotNull(failed).invoke(); requireNotNull(failed).invoke()
            assertEquals("rendering_failure", model.state.value.receiveFailure?.cause)
            assertFalse(indicators.contains(AudioIndicator.ChannelFree))
            model.close()
            assertEquals(1, closed)
        } finally { model.close() }
    }
    @Test fun coordinatorDisconnectPreservesServiceOwnedTraceAndKeepsSupportIndependent() {
        val model = makeViewModel(FakeStore(DEFAULT_SERVER_ADDRESS), FakeConnection())
        try {
            model.detailedTraceChanged(TraceStatus(enabled = true, segment = "segment"))
            model.setDiagnosticsEnabled(true)
            model.disconnect()
            assertTrue(model.diagnosticsState.value.detailedTraceEnabled)
            assertEquals("Recording locally", model.diagnosticsState.value.detailedTraceStatus)
            model.setDiagnosticsEnabled(false)
            assertTrue(model.diagnosticsState.value.detailedTraceEnabled)
            model.detailedTraceChanged(TraceStatus(closed = true))
            assertFalse(model.diagnosticsState.value.detailedTraceEnabled)
            assertFalse(model.diagnosticsState.value.diagnosticsEnabled)
        } finally { model.close() }
    }

    @Test fun traceTeardownNotificationWaitsForTheExistingAudioCleanupCallback() {
        var cleanup: (() -> Unit)? = null
        var closed = 0
        val audio = object : AudioGate {
            override fun start(sender: (ByteArray) -> Boolean) = Unit
            override fun stop(onStopped: () -> Unit) = onStopped()
            override fun play(burstId: String, message: ByteArray) = true
            override fun close(onClosed: () -> Unit) { cleanup = onClosed }
        }
        val model = ChannelViewModel(FakeStore(DEFAULT_SERVER_ADDRESS), FakeConnection(), audio,
            diagnostics = Diagnostics { 0 }, runtimeContext = StandardTestDispatcher(scheduler),
            onClosed = { closed++ })
        model.close(); model.close()
        assertEquals(0, closed)
        requireNotNull(cleanup).invoke()
        assertEquals(1, closed)
    }
    @Test fun expiryDuringPublicSendPreparationKeepsProducedFAndOrdersSkipBeforeEnd() {
        var now = 0L
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val model = makeViewModel(FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio,
            ptt = PttSession { "1" }, diagnostics = Diagnostics { now }, nowMs = { now })
        try {
            model.setChannelCode("ROOM1"); model.connect()
            model.onControl(testSnapshot("ROOM1", 1)); model.pttDown()
            model.onControl(testGrant("1", OLD_BURST, 0, 2000))
            repeat(2) { assertTrue(audio.send(byteArrayOf(it.toByte()))) }
            connection.beforeAudioSend = { now = 5001 }
            assertTrue(audio.send(byteArrayOf(2)))
            assertTrue(connection.audioMessages.isEmpty())
            model.pttUp()
            awaitCondition { connection.finishedBursts.isNotEmpty() }
            assertEquals(OLD_BURST to 3L, connection.finishedBursts.first())
            assertEquals(listOf("skip", "finish"), connection.transportEvents.take(2))
        } finally { model.close() }
    }
    private val scheduler = kotlinx.coroutines.test.TestCoroutineScheduler()
    private fun makeViewModel(
        addressStore: ConnectionPreferences,
        connection: ConnectionClient,
        audio: AudioGate = NoOpAudioGate,
        ptt: PttSession = PttSession(),
        diagnostics: Diagnostics = Diagnostics { scheduler.currentTime },
        healthClient: ServerHealthClient = NoOpServerHealthClient,
        nowMs: () -> Long = diagnostics::monotonicNowMs,
        diagnosticUploader: DiagnosticBatchUploader = OkHttpDiagnosticBatchUploader(),
        runtimeContext: kotlin.coroutines.CoroutineContext = StandardTestDispatcher(scheduler),
    ) = ChannelViewModel(addressStore, connection, audio, ptt, diagnostics, healthClient,
        nowMs, diagnosticUploader, runtimeContext)

    private fun awaitCondition(condition: () -> Boolean) {
        repeat(201) {
            scheduler.runCurrent()
            if (condition()) return
            scheduler.advanceTimeBy(10)
        }
        assertTrue(condition())
    }

    @OptIn(ExperimentalCoroutinesApi::class)
    @Test
    fun coordinatorRetainsDiagnosticPacketAcrossPttPlaybackAndRecovery() = runTest {
        val bodies = mutableListOf<ByteArray>()
        var cancellations = 0
        val audio = ControlledPlaybackAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS), FakeConnection(), audio,
            ptt = PttSession { "1" },
            diagnostics = Diagnostics { testScheduler.currentTime },
            nowMs = { testScheduler.currentTime },
            diagnosticUploader = DiagnosticBatchUploader { _, bytes, completed ->
                bodies += bytes.copyOf()
                val cancel: () -> Unit = { cancellations++; completed(DiagnosticUploadResult(0)) }
                cancel
            },
            runtimeContext = StandardTestDispatcher(testScheduler),
        )
        try {
            viewModel.setChannelCode("ROOM1")
            viewModel.connect()
            viewModel.onControl(testSnapshot("ROOM1", 1))
            viewModel.setDiagnosticsEnabled(true)
            advanceTimeBy(3_201); runCurrent()
            assertEquals(1, bodies.size)
            assertTrue(viewModel.pttDown())
            assertEquals(1, cancellations)
            viewModel.onControl(testGrant("1", OLD_BURST, 0, 20_000))
            advanceTimeBy(3_200); runCurrent()
            assertEquals(1, bodies.size)
            viewModel.pttUp()
            runCurrent()
            viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "complete", 0))
            advanceTimeBy(3_201); runCurrent()
            assertEquals(2, bodies.size)
            assertArrayEquals(bodies[0], bodies[1])
            viewModel.onControl(ControlEvent.BurstStarted(NEW_BURST, 1))
            assertEquals(2, cancellations)
            viewModel.onAudio(downlink(NEW_BURST, 0, 7))
            viewModel.onControl(testSealed(NEW_BURST, 1, 1, "complete"))
            runCurrent()
            assertEquals(1, audio.drainCallbacks.size)
            advanceTimeBy(3_200); runCurrent()
            assertEquals(2, bodies.size)
            viewModel.onReconnecting(1)
            audio.completeDrain(0)
            advanceTimeBy(3_200); runCurrent()
            assertEquals(3, bodies.size)
            assertArrayEquals(bodies[0], bodies[2])
            viewModel.onControl(testSnapshot("ROOM1", 1, generation = 2))
            advanceTimeBy(3_201); runCurrent()
            assertEquals(3, bodies.size)
            assertTrue(viewModel.diagnosticsState.value.diagnosticsEnabled)
            assertTrue(viewModel.diagnosticsState.value.diagnosticsPending)
        } finally { viewModel.close(); runCurrent() }
    }

    @Test
    fun restoresAndSavesServerAddress() {
        val store = FakeStore("ws://10.0.2.2:8000")
        val connection = FakeConnection()
        val viewModel = makeViewModel(store, connection)
        assertEquals("ws://10.0.2.2:8000", viewModel.state.value.serverAddress)
        assertEquals(ECHO_CHANNEL, viewModel.state.value.channelCode)

        viewModel.setChannelCode("room")
        viewModel.connect()

        assertEquals("ws://10.0.2.2:8000", store.saved)
        assertEquals("ROOM", store.savedChannel)
        assertEquals("ROOM", viewModel.state.value.currentChannel)
        assertEquals(SessionStatus.Connecting, viewModel.state.value.status)
        assertEquals("ROOM", connection.channel)
    }

    @Test
    fun restoresLastChannelAndKeepsItAfterDisconnect() {
        val store = FakeStore(DEFAULT_SERVER_ADDRESS, loadedChannel = "room")
        val viewModel = makeViewModel(store, FakeConnection())

        assertEquals("ROOM", viewModel.state.value.channelCode)

        viewModel.connect()
        viewModel.disconnect()

        assertEquals("ROOM", viewModel.state.value.channelCode)
    }

    @Test
    fun echoBecomesSelectedWithoutRemovingOrdinaryHistory() {
        val store = FakeStore(DEFAULT_SERVER_ADDRESS, loadedChannel = "ROOM")
        val viewModel = makeViewModel(store, FakeConnection())

        viewModel.connect(echo = true)

        assertEquals(ECHO_CHANNEL, store.savedChannel)
        assertEquals(ECHO_CHANNEL, viewModel.state.value.channelCode)
        assertEquals(listOf("ROOM", ECHO_CHANNEL), viewModel.state.value.frequencyChoices)
    }

    @Test
    fun ignoresInvalidStoredChannel() {
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS, loadedChannel = "invalid channel!"),
            FakeConnection(),
        )

        assertEquals(ECHO_CHANNEL, viewModel.state.value.channelCode)
    }

    @Test
    fun invalidInputDoesNotStartConnection() {
        val viewModel = makeViewModel(FakeStore(""), FakeConnection())
        viewModel.setServerAddress("bad")
        viewModel.setChannelCode("room")

        viewModel.connect()

        assertNull(viewModel.state.value.currentChannel)
        assertEquals("Enter a valid server address", viewModel.state.value.uiError?.message)
    }


    @Test
    fun validationCanRunBeforePermissionsWithoutStartingConnection() {
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("invalid channel!")

        assertFalse(viewModel.prepareConnection())

        assertNull(connection.channel)
        assertEquals(CHANNEL_CODE_ERROR, viewModel.state.value.uiError?.message)
    }
    @Test
    fun echoDoesNotRequireChannelInput() {
        val viewModel = makeViewModel(FakeStore(""), FakeConnection())
        viewModel.setServerAddress("ws://10.0.2.2:8000")

        viewModel.connect(echo = true)

        assertEquals("ECHO", viewModel.state.value.currentChannel)
    }

    @Test
    fun emptyStoreUsesCurrentDefaultServerAddress() {
        val viewModel = makeViewModel(FakeStore(""), FakeConnection())

        assertEquals(DEFAULT_SERVER_ADDRESS, viewModel.state.value.serverAddress)
    }

    @Test
    fun restoresAndSavesPowerSaveTimeout() {
        val store = FakeStore(DEFAULT_SERVER_ADDRESS, loadedTimeout = 7)
        val viewModel = makeViewModel(store, FakeConnection())

        assertEquals("7", viewModel.state.value.powerSaveTimeoutMinutes)
        viewModel.setPowerSaveTimeoutMinutes("15")

        assertEquals(15, store.savedTimeout)
    }

    @Test
    fun invalidPowerSaveTimeoutDoesNotStartConnection() {
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("room")
        viewModel.setPowerSaveTimeoutMinutes("0")

        viewModel.connect()

        assertNull(viewModel.state.value.currentChannel)
        assertNull(connection.channel)
        assertEquals(
            "Enter power save timeout from 1 to 1440 minutes",
            viewModel.state.value.uiError?.message,
        )
    }

    @Test
    fun pingReportsServerAvailabilityAndFailure() {
        val health = FakeHealth(Result.success(Unit))
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            FakeConnection(),
            healthClient = health,
        )

        viewModel.pingServer()
        assertEquals(DEFAULT_SERVER_ADDRESS, health.address)
        assertEquals("Server available", viewModel.state.value.serverCheckStatus)

        health.result = Result.failure(IOException("timeout"))
        viewModel.pingServer()
        assertEquals("Server unavailable: timeout", viewModel.state.value.serverCheckStatus)
    }

    @Test
    fun debugReportContainsConnectionContextWithoutClearChannelCode() {
        val viewModel = makeViewModel(FakeStore(DEFAULT_SERVER_ADDRESS), FakeConnection())
        viewModel.setChannelCode("SECRET42")
        viewModel.connect()
        viewModel.onConnectionDiagnostic("ConnectException: failed\ninternal detail")

        val report = viewModel.debugReport("1.2.3", "16 (SDK 36)")

        assertTrue(report.contains("server=$DEFAULT_SERVER_ADDRESS"))
        assertTrue(report.contains("channel=normal (redacted)"))
        assertTrue(report.contains("status=Connecting"))
        assertTrue(report.contains("connection=ConnectException: failed"))
        assertTrue(!report.contains("SECRET42"))
        assertTrue(!report.contains("internal detail"))
    }

    @Test
    fun diagnosticsToggleDefaultsOffAndClearsOnDisableAndServerChange() {
        val viewModel = makeViewModel(FakeStore(DEFAULT_SERVER_ADDRESS), FakeConnection(), nowMs = { 0 })
        assertFalse(viewModel.diagnosticsState.value.diagnosticsEnabled)
        viewModel.setDiagnosticsEnabled(true)
        assertTrue(viewModel.diagnosticsState.value.diagnosticsEnabled)
        assertTrue(viewModel.diagnosticsState.value.diagnosticsPending)
        viewModel.setDiagnosticsEnabled(false)
        assertFalse(viewModel.diagnosticsState.value.diagnosticsPending)
        viewModel.setDiagnosticsEnabled(true)
        assertTrue(viewModel.applySettings("wss://other.example", "10"))
        assertFalse(viewModel.diagnosticsState.value.diagnosticsEnabled)
        assertFalse(viewModel.diagnosticsState.value.diagnosticsPending)
        viewModel.close()
    }

    @Test
    fun uplinkQualityUsesTheSameAgeThresholdsForRuntimeAndAckUpdates() {
        var now = 1_000L
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS), FakeConnection(), audio,
            ptt = PttSession { "1" },
            diagnostics = Diagnostics { now }, nowMs = { now },
        )
        try {
            viewModel.setChannelCode("ROOM1")
            viewModel.connect()
            viewModel.onControl(testSnapshot("ROOM1", 1))
            assertTrue(viewModel.pttDown())
            viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
            assertTrue(audio.send(byteArrayOf(7)))
            for ((age, quality) in listOf(
                499L to AudioPathQuality.Good,
                500L to AudioPathQuality.Fair,
                999L to AudioPathQuality.Fair,
                1_000L to AudioPathQuality.Poor,
            )) {
                now = 1_000L + age
                viewModel.onControl(ControlEvent.ChannelState(2, 1, 1, testFloor(OLD_BURST, 0, true)))
                assertEquals(SessionStatus.Transmitting, viewModel.state.value.status)
                assertEquals(quality, viewModel.state.value.audioPathQuality)
                viewModel.onControl(testAck(OLD_BURST, 0))
                assertEquals(quality, viewModel.state.value.audioPathQuality)
            }
            viewModel.onControl(testAck(OLD_BURST, 1))
            assertEquals(AudioPathQuality.Good, viewModel.state.value.audioPathQuality)
        } finally {
            viewModel.close()
        }
    }

    @Test
    fun applyingChannelReconnectsOnlyWhenFrequencyChanges() {
        val store = FakeStore(DEFAULT_SERVER_ADDRESS)
        val connection = FakeConnection()
        val viewModel = makeViewModel(store, connection)
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()

        assertTrue(viewModel.applyChannelCode("room1"))
        assertEquals(1, connection.connectCount)
        assertEquals(0, connection.disconnectCount)

        assertTrue(viewModel.applyChannelCode("echo"))
        assertEquals("ECHO", store.savedChannel)
        assertEquals("ECHO", viewModel.state.value.currentChannel)
        assertEquals(2, connection.connectCount)
        assertEquals(1, connection.disconnectCount)
    }

    @Test
    fun bm008SettingPersistsAcrossDisconnectAndReconnect() {
        val store = FakeStore(DEFAULT_SERVER_ADDRESS)
        val viewModel = makeViewModel(store, FakeConnection())

        assertFalse(viewModel.state.value.headsetSettings.enabled)
        viewModel.setHeadsetSettings(HeadsetSettings(enabled = true))
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.disconnect()
        viewModel.connect()

        assertTrue(viewModel.state.value.headsetSettings.enabled)
        assertEquals(true, store.savedBm008)
    }

    @Test
    fun assignedPttSettingSurvivesChannelLifecycleAndResetCanBeUndone() {
        val store = FakeStore(DEFAULT_SERVER_ADDRESS)
        val viewModel = makeViewModel(store, FakeConnection())
        val saved = HeadsetSettings(true, HeadsetSetup.media(85, ButtonBehavior.Toggle))
        viewModel.setHeadsetSettings(saved)
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.disconnect()
        assertEquals(saved, viewModel.state.value.headsetSettings)
        assertEquals(saved, store.savedPtt)
        viewModel.setHeadsetSettings(HeadsetSettings())
        assertEquals(HeadsetSettings(), store.savedPtt)
        viewModel.setHeadsetSettings(saved)
        assertEquals(saved, store.savedPtt)
        viewModel.close()
    }

    @Test
    fun failedHeadsetSaveKeepsThePreviousAcceptedSetup() {
        val store = object : ConnectionPreferences {
            override fun load() = DEFAULT_SERVER_ADDRESS
            override fun save(value: String) = Unit
            override fun saveHeadsetSettings(value: HeadsetSettings) = false
        }
        val viewModel = makeViewModel(store, FakeConnection())
        val previous = viewModel.state.value.headsetSettings
        assertFalse(viewModel.setHeadsetSettings(HeadsetSettings(true, HeadsetSetup.media(85, ButtonBehavior.Toggle))))
        assertEquals(previous, viewModel.state.value.headsetSettings)
        assertEquals("Could not save the setup. Your previous setup is unchanged.", viewModel.state.value.uiError?.message)
        viewModel.close()
    }
    @Test
    fun applyingSettingsPersistsTogetherAndReconnectsOnlyForServerChange() {
        val store = FakeStore(DEFAULT_SERVER_ADDRESS)
        val connection = FakeConnection()
        val viewModel = makeViewModel(store, connection)
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()

        assertTrue(viewModel.applySettings(DEFAULT_SERVER_ADDRESS, "20"))
        assertEquals(20, store.savedTimeout)
        assertEquals(1, connection.connectCount)

        assertTrue(viewModel.applySettings("wss://other.example", "20"))
        assertEquals("wss://other.example", store.saved)
        assertEquals("wss://other.example", connection.address)
        assertEquals(2, connection.connectCount)
        assertEquals(1, connection.disconnectCount)
    }

    @Test
    fun invalidSettingsAreNotPersisted() {
        val store = FakeStore(DEFAULT_SERVER_ADDRESS)
        val viewModel = makeViewModel(store, FakeConnection())

        assertFalse(viewModel.applySettings("invalid", "10"))
        assertNull(store.saved)
        assertFalse(viewModel.applySettings(DEFAULT_SERVER_ADDRESS, "0"))
        assertNull(store.savedTimeout)
    }

    @Test
    fun pttOnCurrentReadyChannelRequestsImmediately() {
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))

        assertTrue(viewModel.pttDown())

        assertEquals(1, connection.requestCount)
        assertEquals(SessionStatus.Requesting, viewModel.state.value.status)
        viewModel.pttUp()
        viewModel.close()
    }

    @Test
    fun lateJoinCanRequestAsSoonAsForeignFloorIsReleased() {
        val connection = FakeConnection()
        val model = makeViewModel(FakeStore(DEFAULT_SERVER_ADDRESS), connection,
            ptt = PttSession { "1" }, diagnostics = Diagnostics { 0 })
        try {
            model.setChannelCode("ROOM1")
            model.connect()
            val floor = FloorSnapshot(OLD_BURST, 0, false, 0, 3000, 60000)
            val snapshot = testSnapshot("ROOM1", 2, floor = floor).session
            model.onControl(ControlEvent.Snapshot(snapshot.copy(eligibleFromIndex = 1, nextBurstIndex = 1)))
            assertEquals(SessionStatus.Receiving, model.state.value.status)
            model.onControl(ControlEvent.ChannelState(2, 2, 1, null))
            assertEquals(SessionStatus.Ready, model.state.value.status)
            model.pttDown()
            assertEquals(listOf("1"), connection.requestIds)
        } finally { model.close() }
    }

    @Test
    fun pttRequestTimeoutUsesFiveSecondsFromPress() {
        var now = 0L
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = RecordingCaptureAudio(),
            ptt = PttSession { "1" },
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        now = 350 // Foreground preparation took place after the first input edge.
        viewModel.pttDown(pressedAtMs = 0)

        now = 4_999
        viewModel.runSchedulerTickForTest()
        assertTrue(connection.releaseIds.isEmpty())

        now = 5_000
        viewModel.runSchedulerTickForTest()
        assertEquals(listOf("1"), connection.releaseIds)
        assertTrue(viewModel.state.value.pttError.orEmpty().contains("timed out"))
        viewModel.close()
    }

    @Test
    fun deferredRequestGetsOnlyTheRemainderOfThePressDeadline() {
        var now = 0L
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = RecordingCaptureAudio(),
            ptt = PttSession { "1" },
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.pttDown()
        assertTrue(connection.requestIds.isEmpty())
        now = 4_000
        viewModel.onControl(testSnapshot("ROOM1", 1))
        assertEquals(listOf("1"), connection.requestIds)

        now = 4_999
        viewModel.runSchedulerTickForTest()
        assertTrue(connection.releaseIds.isEmpty())

        now = 5_000
        viewModel.runSchedulerTickForTest()
        assertEquals(listOf("1"), connection.releaseIds)
        viewModel.close()
    }

    @Test
    fun matchingGrantJustBeforeTheDeadlineCancelsTheTimeout() {
        var now = 0L
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            ptt = PttSession { "1" },
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()

        now = 4_999
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 7_000))
        now = 5_000
        viewModel.runSchedulerTickForTest()

        assertTrue(connection.releaseIds.isEmpty())
        assertEquals(SessionStatus.Transmitting, viewModel.state.value.status)
        viewModel.close()
    }

    @Test
    fun matchingGrantAtDeadlineCannotEnableCaptureBeforeSchedulerRuns() {
        var now = 0L
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val model = makeViewModel(FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio,
            ptt = PttSession { "1" }, diagnostics = Diagnostics { now }, nowMs = { now })
        model.setChannelCode("ROOM1"); model.connect(); model.onControl(testSnapshot("ROOM1", 1))
        model.pttDown()
        now = 5_000
        model.onControl(testGrant("1", OLD_BURST, 0, 7_000))
        assertEquals(0, audio.grantCount)
        assertEquals(listOf("1"), connection.releaseIds)
        assertEquals(listOf(OLD_BURST to 0L), connection.finishedBursts)
        assertFalse(model.isPttHeld())
        model.close()
    }

    @Test
    fun reconnectCannotRestartAnExpiredPhysicalAttempt() {
        var now = 0L
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val model = makeViewModel(FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio,
            ptt = PttSession { "1" }, diagnostics = Diagnostics { now }, nowMs = { now })
        model.setChannelCode("ROOM1"); model.connect(); model.onControl(testSnapshot("ROOM1", 1))
        model.pttDown()
        now = 4_000
        model.onReconnecting(1)
        now = 5_000
        model.onControl(testSnapshot("ROOM1", 1, generation = 2))
        assertEquals(listOf("1"), connection.requestIds)
        assertEquals(listOf("1"), connection.releaseIds)
        assertEquals(0, audio.grantCount)
        assertFalse(model.isPttHeld())
        model.close()
    }

    @Test
    fun releaseAtTimeoutBoundaryCancelsTheDeadline() {
        var now = 0L
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = RecordingCaptureAudio(),
            ptt = PttSession { "1" },
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()

        now = 5_000
        viewModel.pttUp()
        viewModel.runSchedulerTickForTest()

        assertEquals(listOf("1"), connection.releaseIds)
        assertNull(viewModel.state.value.pttError)
        assertEquals(SessionStatus.Ready, viewModel.state.value.status)
        viewModel.close()
    }

    @Test
    fun oldRequestDeadlineCannotCancelTheNextRequest() {
        var now = 0L
        var request = 0
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = RecordingCaptureAudio(),
            ptt = PttSession { "${++request}" },
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()

        now = 100
        viewModel.pttUp()
        viewModel.pttDown()
        now = 5_000
        viewModel.runSchedulerTickForTest()

        assertEquals(listOf("1", "2"), connection.requestIds)
        assertEquals(listOf("1"), connection.releaseIds)
        assertEquals(SessionStatus.Requesting, viewModel.state.value.status)
        viewModel.close()
    }

    @Test
    fun capacityWarningSoundsOncePerTransmissionAndRetainsUplinkForRetry() {
        var now = 0L
        var request = 0
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val model = makeViewModel(FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio,
            ptt = PttSession { "${++request}" }, diagnostics = Diagnostics { now }, nowMs = { now })
        model.setChannelCode("ROOM1"); model.connect(); model.onControl(testSnapshot("ROOM1", 1))

        fun checkTransmission(burstId: String, index: Long, rejectedCount: Int) {
            model.pttDown()
            model.onControl(testGrant(request.toString(), burstId, index, 2_000))
            repeat(3) { assertTrue(audio.send(byteArrayOf(it.toByte()))) }
            val original = connection.audioMessages.last()
            val rejection = ControlEvent.AudioRejected(burstId, 0, 3, "server_busy")
            val before = connection.audioMessages.size
            if (index == 1L) model.pttUp()
            model.onControl(rejection)
            model.onControl(rejection)
            assertEquals(rejectedCount, audio.indicators.count { it == AudioIndicator.PttRejected })
            assertEquals(PttNoticeKind.Warning, model.state.value.pttNotice?.kind)
            assertTrue(model.state.value.pttNotice?.message.orEmpty().contains("capacity"))
            assertEquals(index == 0L, model.isPttHeld())
            if (index == 0L) assertEquals(SessionStatus.Transmitting, model.state.value.status)
            assertTrue(connection.audioMessages.size > before)
            assertTrue(original.contentEquals(connection.audioMessages.last()))

            model.onControl(testAck(burstId, 3))
            model.pttUp()
            model.onControl(testEnded(burstId, index, "sealed", "complete", 3).copy(requestId = request.toString()))
        }

        checkTransmission(OLD_BURST, 0, 1)
        now = 100
        checkTransmission(NEW_BURST, 1, 2)
        model.close()
    }

    @Test
    fun terminalAfterResumeRequiresANewPhysicalPress() {
        var request = 0
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            ptt = PttSession { "${++request}" },
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        assertTrue(viewModel.pttDown())
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
        assertEquals(SessionStatus.Transmitting, viewModel.state.value.status)

        viewModel.onReconnecting(1)
        viewModel.onControl(testSnapshot("ROOM1", 1).copy(session = testSnapshot("ROOM1", 1).session.copy(generation = 2)))
        assertEquals(listOf("1"), connection.requestIds)

        viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "complete", 0))
        assertEquals(SessionStatus.Busy, viewModel.state.value.status)
        assertEquals(listOf("1"), connection.requestIds)
        viewModel.pttUp()
        assertTrue(viewModel.pttDown())
        viewModel.onControl(testGrant("2", NEW_BURST, 1, 2_000))
        assertEquals(SessionStatus.Transmitting, viewModel.state.value.status)
        viewModel.close()
    }

    @Test
    fun lostGrantReusesRequestIdWhenResumeSnapshotShowsOwnedFloor() {
        var request = 0
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            ptt = PttSession { "${++request}" },
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        assertEquals(1, audio.startCount)
        assertEquals(0, audio.grantCount)

        viewModel.onReconnecting(1)
        viewModel.onControl(
            testSnapshot(
                "ROOM1",
                1,
                generation = 2,
                floor = testFloor(OLD_BURST, 0, owned = true),
            ),
        )

        assertEquals(listOf("1", "1"), connection.requestIds)
        assertEquals(SessionStatus.Requesting, viewModel.state.value.status)
        assertEquals(0, audio.grantCount)

        viewModel.onControl(testGrant("stale-request", NEW_BURST, 1, 2_000))
        assertEquals(0, audio.grantCount)
        assertTrue(connection.finishedBursts.isEmpty())

        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
        assertEquals(1, audio.grantCount)
        assertEquals(SessionStatus.Transmitting, viewModel.state.value.status)
        viewModel.close()
    }

    @Test
    fun repeatedReconnectWhileAwaitingGrantReusesOriginalRequestId() {
        var request = 0
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = RecordingCaptureAudio(),
            ptt = PttSession { "${++request}" },
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()

        viewModel.onReconnecting(1)
        viewModel.onReconnecting(2)
        viewModel.onControl(
            testSnapshot(
                "ROOM1",
                1,
                generation = 2,
                floor = testFloor(OLD_BURST, 0, owned = true),
            ),
        )

        assertEquals(listOf("1", "1"), connection.requestIds)
        assertEquals(SessionStatus.Requesting, viewModel.state.value.status)
        viewModel.close()
    }

    @Test
    fun offlineReleaseSendsOriginalCancelAfterOwnedResumeSnapshot() {
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            ptt = PttSession { "1" },
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()

        viewModel.onReconnecting(1)
        viewModel.pttUp()
        viewModel.onControl(
            testSnapshot(
                "ROOM1",
                1,
                generation = 2,
                floor = testFloor(OLD_BURST, 0, owned = true),
            ),
        )

        assertEquals(listOf("1"), connection.releaseIds)
        assertEquals(SessionStatus.Ready, viewModel.state.value.status)
        viewModel.close()
    }

    @Test
    fun resumeWaitsForCaptureStopAndDoesNotInventFreshRequest() {
        var request = 0
        val connection = FakeConnection()
        val audio = DeferredCaptureStopAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            ptt = PttSession { "${++request}" },
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))

        viewModel.onReconnecting(1)
        viewModel.onControl(testSnapshot("ROOM1", 1, generation = 2))

        assertEquals(listOf("request"), connection.pttEvents)
        assertEquals(SessionStatus.Releasing, viewModel.state.value.status)
        audio.completeStop()

        awaitCondition { connection.pttEvents == listOf("request", "finish") }
        viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "complete", 0))
        awaitCondition { connection.pttEvents == listOf("request", "finish") }
        assertEquals(listOf("1"), connection.requestIds)
        viewModel.close()
    }

    @Test
    fun heldRecoveryDoesNotRestartAfterRemotePlaybackDrains() {
        var request = 0
        val connection = FakeConnection()
        val audio = ControlledPlaybackAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            ptt = PttSession { "${++request}" },
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))

        viewModel.onReconnecting(1)
        viewModel.onControl(
            testSnapshot(
                "ROOM1",
                2,
                generation = 2,
                floor = testFloor(NEW_BURST, 1, owned = false),
            ),
        )
        awaitCondition { connection.finishedBursts.any { it.first == OLD_BURST } }
        viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "complete", 0))
        assertEquals(listOf("1"), connection.requestIds)

        viewModel.onControl(ControlEvent.BurstStarted(NEW_BURST, 1))
        viewModel.onAudio(downlink(NEW_BURST, 0, 1))
        viewModel.onControl(testSealed(NEW_BURST, 1, 1, "complete"))
        awaitCondition { audio.drainCallbacks.size == 1 }
        audio.completeDrain(0)

        awaitCondition { connection.requestIds == listOf("1") }
        assertEquals(SessionStatus.Ready, viewModel.state.value.status)
        viewModel.close()
    }

    @Test
    fun rejectedOldEndRetriesWithoutStartingAnotherRequest() {
        var request = 0
        val connection = FakeConnection().also { it.acceptFinish = false }
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            ptt = PttSession { "${++request}" },
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))

        viewModel.onReconnecting(1)
        viewModel.onControl(testSnapshot("ROOM1", 1, generation = 2))

        assertEquals(listOf("1"), connection.requestIds)
        assertEquals(SessionStatus.Releasing, viewModel.state.value.status)
        connection.acceptFinish = true

        awaitCondition { connection.pttEvents.count { it == "finish" } >= 2 }
        viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "complete", 0))
        awaitCondition { connection.requestIds == listOf("1") }
        assertEquals(1, connection.pttEvents.count { it == "request" })
        viewModel.close()
    }

    @Test
    fun reconnectWhileFinishingWaitsForOldTerminalConfirmation() {
        var request = 0
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            ptt = PttSession { "${++request}" },
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
        viewModel.onReconnecting(1)
        viewModel.onControl(testSnapshot("ROOM1", 1, generation = 2))

        viewModel.onReconnecting(2)
        viewModel.onControl(testSnapshot("ROOM1", 1, generation = 3))

        assertEquals(listOf("1"), connection.requestIds)
        assertEquals(SessionStatus.Releasing, viewModel.state.value.status)
        viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "complete", 0))
        assertEquals(listOf("1"), connection.requestIds)
        viewModel.close()
    }

    @Test
    fun manualSameTargetReconnectUsesCaptureStopBarrier() {
        var request = 0
        val connection = FakeConnection()
        val audio = DeferredCaptureStopAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            ptt = PttSession { "${++request}" },
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()

        viewModel.onConnectionError()
        viewModel.reconnect()
        viewModel.onControl(testSnapshot("ROOM1", 1, generation = 2))
        assertEquals(listOf("1"), connection.requestIds)

        audio.completeStop()
        assertEquals(listOf("1", "1"), connection.requestIds)
        viewModel.close()
    }

    @Test
    fun unknownGrantCannotStartOrFinishAnUnrelatedOperation() {
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))

        viewModel.onControl(testGrant("unknown", OLD_BURST, 0, 2_000))

        assertEquals(SessionStatus.Ready, viewModel.state.value.status)
        assertTrue(connection.finishedBursts.isEmpty())
        viewModel.close()
    }

    @Test
    fun missingAckDoesNotInventASecondLivenessWatchdog() {
        var now = 0L
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val vm = makeViewModel(FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio,
            PttSession { "1" }, nowMs = { now })
        vm.setChannelCode("ROOM1"); vm.connect(); vm.onControl(testSnapshot("ROOM1", 1))
        vm.pttDown(); vm.onControl(testGrant("1", OLD_BURST, 0, 6000))
        repeat(3) { assertTrue(audio.send(byteArrayOf(7))) }
        now = 3001; vm.runSchedulerTickForTest()
        assertEquals(1, connection.connectCount)
        assertEquals(SessionStatus.Transmitting, vm.state.value.status)
        vm.onReconnecting(1)
        vm.onControl(testSnapshot("ROOM1", 1, generation = 2,
            floor = testFloor(OLD_BURST, 0, true).copy(leaseExpiresAtMs = 6000)))
        assertTrue(connection.audioMessages.size >= 2)
        assertArrayEquals(connection.audioMessages.first(), connection.audioMessages.last())
        vm.close()
    }

    @Test
    fun freshAudioGroupsThreeFramesAndFlushesTheTailAtFortyMillisecondsOrStop() {
        var now = 0L
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio = audio,
            ptt = PttSession { "1" }, diagnostics = Diagnostics { now }, nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))

        assertTrue(audio.send(byteArrayOf(1)))
        now = 20
        assertTrue(audio.send(byteArrayOf(2)))
        assertTrue(connection.audioMessages.isEmpty())
        now = 39
        viewModel.runSchedulerTickForTest()
        assertTrue(connection.audioMessages.isEmpty())
        now = 40
        viewModel.runSchedulerTickForTest()
        assertEquals(1, connection.audioMessages.size)
        assertEquals(2, AudioFrameCodec.decode(connection.audioMessages[0], MediaDirection.Uplink).opusPackets.size)

        now = 60
        assertTrue(audio.send(byteArrayOf(3)))
        now = 80
        assertTrue(audio.send(byteArrayOf(4)))
        now = 100
        assertTrue(audio.send(byteArrayOf(5)))
        assertEquals(2, connection.audioMessages.size)
        val group = AudioFrameCodec.decode(connection.audioMessages[1], MediaDirection.Uplink)
        assertEquals(2L, group.firstSequence)
        assertEquals(3, group.opusPackets.size)

        now = 120
        assertTrue(audio.send(byteArrayOf(6)))
        viewModel.pttUp()
        awaitCondition { connection.finishedBursts.contains(OLD_BURST to 6L) }
        assertEquals(3, connection.audioMessages.size)
        val tail = AudioFrameCodec.decode(connection.audioMessages[2], MediaDirection.Uplink)
        assertEquals(5L, tail.firstSequence)
        assertEquals(1, tail.opusPackets.size)
        viewModel.close()
    }

    @Test
    fun captureStopIncludesTailBeforeFreezingAndBlocksNewPttUntilSealed() {
        val connection = FakeConnection()
        val audio = DeferredCaptureStopAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio = audio,
            ptt = PttSession { "1" }, diagnostics = Diagnostics { 0 }, nowMs = { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
        assertTrue(audio.send(byteArrayOf(1)))
        viewModel.pttUp()
        viewModel.onControl(testEnded(OLD_BURST, 0, "draining", "released", 2))
        assertFalse(viewModel.pttDown())
        assertTrue(connection.finishedBursts.isEmpty())
        assertFalse(audio.indicators.contains(AudioIndicator.ChannelFree))
        assertTrue(audio.send(byteArrayOf(2)))
        assertEquals(2, AudioFrameCodec.decode(connection.audioMessages.single(), MediaDirection.Uplink).opusPackets.size)
        assertTrue(connection.finishedBursts.isEmpty())
        audio.completeStop()
        assertEquals(listOf(OLD_BURST to 2L), connection.finishedBursts)
        assertFalse(audio.send(byteArrayOf(3)))
        assertFalse(viewModel.pttDown())
        assertEquals(SessionStatus.Releasing, viewModel.state.value.status)
        viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "complete", 2))
        viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "expired", 1))
        assertEquals(1, audio.indicators.count { it == AudioIndicator.ChannelFree })
        assertFalse(audio.indicators.contains(AudioIndicator.TransmissionInterrupted))
        assertTrue(viewModel.pttDown())
        assertEquals(2, connection.requestCount)
        viewModel.close()
    }

    @Test
    fun earlySealedKeepsLocalWatermarkAndFirstTerminal() {
        for (serverFinal in listOf(1L, 3L)) {
            val connection = FakeConnection()
            val audio = DeferredCaptureStopAudio()
            val viewModel = makeViewModel(
                FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio = audio,
                ptt = PttSession { "1" }, diagnostics = Diagnostics { 0 }, nowMs = { 0 },
            )
            viewModel.setChannelCode("ROOM1")
            viewModel.connect()
            viewModel.onControl(testSnapshot("ROOM1", 1))
            viewModel.pttDown()
            viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
            assertTrue(audio.send(byteArrayOf(1)))
            viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "complete", serverFinal))
            assertTrue(audio.send(byteArrayOf(2)))
            viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "complete", 2))
            audio.completeStop()
            assertEquals(1, audio.indicators.count { it == AudioIndicator.TransmissionInterrupted })
            assertTrue(connection.finishedBursts.isEmpty())
            assertTrue(connection.audioMessages.isEmpty())
            assertEquals(SessionStatus.Ready, viewModel.state.value.status)
            viewModel.close()
        }
    }

    @Test
    fun earlyExactSealConfirmsOnlyAfterCaptureStops() {
        val connection = FakeConnection()
        val audio = DeferredCaptureStopAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio = audio,
            ptt = PttSession { "1" }, diagnostics = Diagnostics { 0 }, nowMs = { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
        assertTrue(audio.send(byteArrayOf(1)))
        viewModel.pttUp()
        viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "complete", 1))
        assertEquals(SessionStatus.Releasing, viewModel.state.value.status)
        assertFalse(audio.indicators.contains(AudioIndicator.ChannelFree))
        audio.completeStop()
        assertEquals(SessionStatus.Ready, viewModel.state.value.status)
        assertEquals(1, audio.indicators.count { it == AudioIndicator.ChannelFree })
        assertFalse(audio.send(byteArrayOf(2)))
        viewModel.close()
    }

    @Test
    fun rejectedRangeKeepsLocalFinalCountUntilAuthoritativeSeal() {
        for (reason in listOf("invalid_range", "unknown_burst")) {
            val connection = FakeConnection()
            val audio = RecordingCaptureAudio()
            val viewModel = makeViewModel(
                FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio = audio,
                ptt = PttSession { "1" }, diagnostics = Diagnostics { 0 }, nowMs = { 0 },
            )
            viewModel.setChannelCode("ROOM1")
            viewModel.connect()
            viewModel.onControl(testSnapshot("ROOM1", 1))
            viewModel.pttDown()
            viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
            assertTrue(audio.send(byteArrayOf(1)))
            viewModel.onControl(ControlEvent.AudioRejected(OLD_BURST, 0, 1, reason))
            assertEquals(SessionStatus.Releasing, viewModel.state.value.status)
            assertEquals(listOf(OLD_BURST to 1L), connection.finishedBursts)
            assertFalse(viewModel.pttDown())
            viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "complete", 0))
            assertEquals(1, audio.indicators.count { it == AudioIndicator.TransmissionInterrupted })
            assertFalse(audio.indicators.contains(AudioIndicator.ChannelFree))
            assertEquals(SessionStatus.Ready, viewModel.state.value.status)
            viewModel.close()
        }
    }

    @Test
    fun exactServerCountCannotConfirmPriorInterruptionOrExpiredSeal() {
        for (priorInterruption in listOf(true, false)) {
            val connection = FakeConnection()
            val audio = RecordingCaptureAudio()
            val viewModel = makeViewModel(
                FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio = audio,
                ptt = PttSession { "1" }, diagnostics = Diagnostics { 0 }, nowMs = { 0 },
            )
            viewModel.setChannelCode("ROOM1")
            viewModel.connect()
            viewModel.onControl(testSnapshot("ROOM1", 1))
            viewModel.pttDown()
            viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
            assertTrue(audio.send(byteArrayOf(1)))
            viewModel.pttUp()
            if (priorInterruption) {
                viewModel.onControl(ControlEvent.AudioRejected(OLD_BURST, 0, 1, "invalid_range"))
            }
            viewModel.onControl(testEnded(
                OLD_BURST, 0, "sealed", if (priorInterruption) "complete" else "expired", 1,
            ))
            assertFalse(audio.indicators.contains(AudioIndicator.ChannelFree))
            assertEquals(1, audio.indicators.count { it == AudioIndicator.TransmissionInterrupted })
            assertEquals(SessionStatus.Ready, viewModel.state.value.status)
            viewModel.close()
        }
    }

    @Test
    fun completionDeadlineIncludesResumeWindowAndSurvivesResume() {
        val horizon = 5_000
        var now = 0L
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio = audio,
            ptt = PttSession { "1" }, diagnostics = Diagnostics { now }, nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1, horizon = horizon))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
        assertTrue(audio.send(byteArrayOf(1)))
        viewModel.pttUp()
        viewModel.onControl(testAck(OLD_BURST, 1))
        viewModel.onControl(testEnded(OLD_BURST, 0, "draining", "released", 1))
        viewModel.onReconnecting(1)
        viewModel.onControl(testSnapshot("ROOM1", 1, generation = 2, horizon = horizon))
        for (second in 1 until horizon / 1_000) {
            now = second * 1_000L
            viewModel.runSchedulerTickForTest()
            assertEquals(second + 2, connection.finishedBursts.size)
            assertEquals(0, connection.disconnectCount)
        }
        now = horizon + 3_000L
        viewModel.runSchedulerTickForTest()
        assertEquals(SessionStatus.Releasing, viewModel.state.value.status)
        assertFalse(viewModel.pttDown())
        now += 1
        viewModel.runSchedulerTickForTest()
        assertEquals(SessionStatus.ConnectionError, viewModel.state.value.status)
        assertEquals(1, connection.disconnectCount)
        val endCount = connection.finishedBursts.size
        assertTrue(endCount >= 2)
        viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "complete", 1))
        now += 5_000
        viewModel.runSchedulerTickForTest()
        assertEquals(endCount, connection.finishedBursts.size)
        assertEquals(1, connection.requestCount)
        assertFalse(audio.send(byteArrayOf(2)))
        viewModel.close()
    }

    @Test
    fun sealedArrivalUsesAnExclusiveDeadlineBeforeTheSchedulerRuns() {
        val horizon = 5_000
        for (arrival in listOf(7_999L, 8_000L, 8_001L)) {
            var now = 0L
            val connection = FakeConnection()
            val viewModel = makeViewModel(
                FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio = RecordingCaptureAudio(),
                ptt = PttSession { "1" }, diagnostics = Diagnostics { now }, nowMs = { now },
            )
            viewModel.setChannelCode("ROOM1")
            viewModel.connect()
            viewModel.onControl(testSnapshot("ROOM1", 1, horizon = horizon))
            viewModel.pttDown()
            viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
            viewModel.pttUp()
            now = arrival
            viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "complete", 0))
            assertEquals(if (arrival <= 8_000) SessionStatus.Ready else SessionStatus.ConnectionError,
                viewModel.state.value.status)
            viewModel.close()
        }
    }

    @Test
    fun closeFencesPendingStopCallback() {
        val connection = FakeConnection()
        val audio = DeferredCaptureStopAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio = audio,
            ptt = PttSession { "1" }, diagnostics = Diagnostics { 0 }, nowMs = { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
        viewModel.pttUp()
        viewModel.close()
        audio.completeStop()
        assertTrue(connection.finishedBursts.isEmpty())
        assertFalse(audio.send(byteArrayOf(1)))
    }

    @Test
    fun lateCaptureStopCannotContinueAfterFailureOrReconnect() {
        var now = 0L
        val connection = FakeConnection()
        val audio = DeferredCaptureStopAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio = audio,
            ptt = PttSession { "1" }, diagnostics = Diagnostics { now }, nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
        viewModel.pttUp()
        now = 1_000
        audio.completeStop()
        assertEquals(SessionStatus.ConnectionError, viewModel.state.value.status)
        viewModel.reconnect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        audio.completeStop()
        assertTrue(connection.finishedBursts.isEmpty())
        assertFalse(audio.send(byteArrayOf(1)))
        assertEquals(SessionStatus.Ready, viewModel.state.value.status)
        viewModel.close()
    }

    @Test
    fun captureStopBoundaryKeepsTailAndRejectsLateCallbacks() {
        for (stopAt in listOf(999L, 1_000L, 1_001L)) {
            var now = 0L
            val connection = FakeConnection()
            val audio = DeferredCaptureStopAudio()
            val viewModel = makeViewModel(
                FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio = audio,
                ptt = PttSession { "1" }, diagnostics = Diagnostics { now }, nowMs = { now },
            )
            viewModel.setChannelCode("ROOM1")
            viewModel.connect()
            viewModel.onControl(testSnapshot("ROOM1", 1))
            viewModel.pttDown()
            viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
            assertTrue(audio.send(byteArrayOf(1)))
            viewModel.pttUp()
            now = stopAt
            if (stopAt < 1_000L) assertTrue(audio.send(byteArrayOf(2)))
            audio.completeStop()
            audio.completeStop()
            if (stopAt < 1_000L) {
                assertEquals(listOf(OLD_BURST to 2L), connection.finishedBursts)
                assertFalse(audio.send(byteArrayOf(3)))
                viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "complete", 2))
                assertEquals(SessionStatus.Ready, viewModel.state.value.status)
                assertEquals(1, audio.indicators.count { it == AudioIndicator.ChannelFree })
            } else {
                assertEquals(SessionStatus.ConnectionError, viewModel.state.value.status)
                assertTrue(connection.finishedBursts.isEmpty())
                viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "complete", 2))
                assertEquals(SessionStatus.ConnectionError, viewModel.state.value.status)
            }
            viewModel.close()
        }
    }

    @Test
    fun duplicateCaptureStopCannotExtendTheFrozenCompletionDeadline() {
        var now = 0L
        val connection = FakeConnection()
        val audio = DeferredCaptureStopAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio = audio,
            ptt = PttSession { "1" }, diagnostics = Diagnostics { now }, nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
        assertTrue(audio.send(byteArrayOf(1)))
        viewModel.pttUp()
        audio.completeStop()
        viewModel.onControl(testAck(OLD_BURST, 1))
        now = 1L
        audio.completeStop()
        assertEquals(listOf(OLD_BURST to 1L), connection.finishedBursts)
        now = 8_000L
        viewModel.runSchedulerTickForTest()
        assertEquals(SessionStatus.Releasing, viewModel.state.value.status)
        now = 8_001L
        viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "complete", 1))
        assertEquals(SessionStatus.ConnectionError, viewModel.state.value.status)
        assertEquals(0, audio.indicators.count { it == AudioIndicator.ChannelFree })
        assertFalse(audio.send(byteArrayOf(2)))
        viewModel.close()
    }

    @Test
    fun sealedShorterPrefixReportsInterruptedAfterTheOutgoingFramesWereCleared() {
        var now = 0L
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio = audio,
            ptt = PttSession { "1" }, diagnostics = Diagnostics { now }, nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
        repeat(3) { assertTrue(audio.send(byteArrayOf(it.toByte()))) }
        viewModel.pttUp()
        awaitCondition { connection.finishedBursts.contains(OLD_BURST to 3L) }

        viewModel.onControl(testEnded(OLD_BURST, 0, "draining", "lease_expired", null))
        viewModel.onControl(testAck(OLD_BURST, 2))
        now = 6_000
        viewModel.runSchedulerTickForTest()
        viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "complete", 2))

        assertEquals(1, audio.indicators.count { it == AudioIndicator.TransmissionInterrupted })
        viewModel.close()
    }

    @Test
    fun cumulativeAckBeforeBoundaryPreventsReconnect() {
        var now = 0L
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            ptt = PttSession { "1" },
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
        assertTrue(audio.send(byteArrayOf(7)))
        assertTrue(audio.send(byteArrayOf(8)))

        now = 2_999
        viewModel.onControl(testAck(OLD_BURST, 1))
        now = 5_998
        viewModel.runSchedulerTickForTest()

        assertEquals(1, connection.connectCount)
        viewModel.close()
    }

    @Test
    fun cumulativeAckRemovesOnlyAcceptedPrefixBeforeReconnectReplay() {
        var now = 0L
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            ptt = PttSession { "1" },
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
        val packets = List(52) { sequence ->
            byteArrayOf(sequence.toByte(), (255 - sequence).toByte())
        }
        packets.forEachIndexed { sequence, packet ->
            now = sequence * 20L
            assertTrue(audio.send(packet))
        }
        assertEquals(17, connection.audioMessages.size)

        viewModel.onControl(testAck(OLD_BURST, 50))
        viewModel.onReconnecting(1)
        viewModel.onControl(
            testSnapshot(
                "ROOM1",
                1,
                generation = 2,
                floor = testFloor(OLD_BURST, 0, owned = true),
            ),
        )
        awaitCondition { connection.audioMessages.size == 18 }

        val replay = AudioFrameCodec.decode(
            connection.audioMessages.last(),
            MediaDirection.Uplink,
        )
        assertEquals(OLD_BURST, replay.burstId)
        assertEquals(50L, replay.firstSequence)
        assertEquals(packets.drop(50).map { it.toList() }, replay.opusPackets.map { it.toList() })

        viewModel.onControl(testAck(OLD_BURST, 52))
        viewModel.onReconnecting(2)
        viewModel.onControl(
            testSnapshot(
                "ROOM1",
                1,
                generation = 3,
                floor = testFloor(OLD_BURST, 0, owned = true),
            ),
        )
        viewModel.pttUp()
        awaitCondition { connection.finishedBursts.contains(OLD_BURST to 52L) }
        assertEquals(18, connection.audioMessages.size)
        viewModel.close()
    }

    @Test
    fun offlineReleaseReplaysAudioBeforeBurstEnd() {
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            ptt = PttSession { "1" },
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
        assertTrue(audio.send(byteArrayOf(7)))

        viewModel.onReconnecting(1)
        connection.acceptFinish = false
        viewModel.pttUp()
        connection.transportEvents.clear()
        connection.acceptFinish = true

        viewModel.onControl(testSnapshot("ROOM1", 1, generation = 2))
        awaitCondition { connection.transportEvents.contains("finish") }

        assertEquals(listOf("audio", "finish"), connection.transportEvents.take(2))
        viewModel.close()
    }

    @Test
    fun wrongControlIndexPreservesCurrentAndFollowingBurst() {
        for (wrong in listOf(testSealed(OLD_BURST, 4, 1, "complete"),
                testGaps(OLD_BURST, 4, listOf(AudioSequenceRange(1, 1))))) {
            val audio = ControlledPlaybackAudio()
            val model = makeViewModel(FakeStore(DEFAULT_SERVER_ADDRESS), FakeConnection(), audio = audio)
            try {
                model.setChannelCode("ROOM1"); model.connect()
                model.onControl(testSnapshot("ROOM1", 2))
                model.onControl(ControlEvent.BurstStarted(OLD_BURST, 0))
                model.onAudio(downlink(OLD_BURST, 0, 1))
                model.onControl(wrong)
                model.onAudio(downlink(OLD_BURST, 1, 2))
                model.onControl(testSealed(OLD_BURST, 0, 2, "complete"))
                model.onControl(ControlEvent.BurstStarted(NEW_BURST, 1))
                model.onAudio(downlink(NEW_BURST, 0, 3))
                model.onControl(testSealed(NEW_BURST, 1, 1, "complete"))
                scheduler.runCurrent()
                assertEquals(wrong.toString(), listOf<Byte>(1, 2, 3), audio.acceptedPackets.map { it.single() })
                assertTrue(audio.acceptedLosses.isEmpty())
            } finally { model.close() }
        }
    }

    @Test
    fun nextBurstDuringPreviousDrainKeepsReceivingAndSuppressesOldChannelFree() {
        val audio = ControlledPlaybackAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            FakeConnection(),
            audio = audio,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 2))
        viewModel.onControl(ControlEvent.BurstStarted(OLD_BURST, 0))
        viewModel.onAudio(downlink(OLD_BURST, 0, 1))
        viewModel.onControl(testSealed(OLD_BURST, 0, 1, "complete"))
        awaitCondition { audio.drainCallbacks.size == 1 }

        viewModel.onControl(ControlEvent.BurstStarted(NEW_BURST, 1))
        assertEquals(SessionStatus.Receiving, viewModel.state.value.status)
        assertEquals(2, audio.playbackStarts)
        audio.completeDrain(0)

        assertEquals(SessionStatus.Receiving, viewModel.state.value.status)
        assertFalse(audio.indicators.contains(AudioIndicator.ChannelFree))
        viewModel.close()
    }

    @Test
    fun playbackReceivesBurstIdentityForFramesAndLeadingLoss() {
        val audio = ControlledPlaybackAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            FakeConnection(),
            audio = audio,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 2))

        viewModel.onControl(ControlEvent.BurstStarted(OLD_BURST, 0))
        viewModel.onAudio(downlink(OLD_BURST, 0, 1))
        viewModel.onControl(testSealed(OLD_BURST, 0, 1, "complete"))
        awaitCondition { audio.acceptedBurstIds.map { it.substringAfterLast('/') }.size == 1 }

        viewModel.onControl(ControlEvent.BurstStarted(NEW_BURST, 1))
        viewModel.onControl(
            testGaps(NEW_BURST, 1, listOf(AudioSequenceRange(0, 1))),
        )
        viewModel.onAudio(downlink(NEW_BURST, 1, 2))
        viewModel.onControl(testSealed(NEW_BURST, 1, 2, "complete"))
        awaitCondition { audio.acceptedBurstIds.map { it.substringAfterLast('/') }.size == 2 && audio.acceptedLosses.map { it.first.substringAfterLast('/') to it.second }.size == 1 }

        assertEquals(listOf(OLD_BURST, NEW_BURST), audio.acceptedBurstIds.map { it.substringAfterLast('/') })
        assertEquals(listOf(NEW_BURST to 1), audio.acceptedLosses.map { it.first.substringAfterLast('/') to it.second })
        viewModel.close()
    }

    @Test
    fun emptyBurstDoesNotCreateAPlaybackEventOrHideTheNextBurstIdentity() {
        val audio = ControlledPlaybackAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            FakeConnection(),
            audio = audio,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 2))

        viewModel.onControl(ControlEvent.BurstStarted(OLD_BURST, 0))
        viewModel.onControl(testSealed(OLD_BURST, 0, 0, "complete"))
        viewModel.onControl(ControlEvent.BurstStarted(NEW_BURST, 1))
        viewModel.onAudio(downlink(NEW_BURST, 0, 9))
        viewModel.onControl(testSealed(NEW_BURST, 1, 1, "complete"))
        awaitCondition { audio.acceptedBurstIds.map { it.substringAfterLast('/') }.size == 1 }

        assertEquals(listOf(NEW_BURST), audio.acceptedBurstIds.map { it.substringAfterLast('/') })
        assertTrue(audio.acceptedLosses.isEmpty())
        viewModel.close()
    }

    @Test
    fun reconnectWithRetainedIncomingStateDoesNotRestartFakePlayback() {
        val audio = ControlledPlaybackAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            FakeConnection(),
            audio = audio,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 2))
        viewModel.onControl(ControlEvent.BurstStarted(OLD_BURST, 0))
        assertEquals(1, audio.playbackStarts)

        viewModel.onReconnecting(1)
        viewModel.onControl(testSnapshot("ROOM1", 2, generation = 2))

        assertEquals(1, audio.playbackStarts)
        assertEquals(SessionStatus.Receiving, viewModel.state.value.status)
        viewModel.close()
    }

    @Test
    fun reconnectKeepsPlaybackActiveUntilAudioDrainCompletes() {
        val audio = ControlledPlaybackAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            FakeConnection(),
            audio = audio,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 2))
        viewModel.onControl(ControlEvent.BurstStarted(OLD_BURST, 0))
        viewModel.onAudio(downlink(OLD_BURST, 0, 1))
        viewModel.onControl(testSealed(OLD_BURST, 0, 1, "complete"))
        awaitCondition { audio.drainCallbacks.size == 1 }

        viewModel.onReconnecting(1)

        assertEquals(SessionStatus.Reconnecting, viewModel.state.value.status)
        assertTrue(viewModel.state.value.playbackActive)
        assertEquals(HaloCenterIcon.Volume, haloVisualSpec(viewModel.state.value).centerIcon)

        audio.completeDrain(0)

        assertEquals(SessionStatus.Reconnecting, viewModel.state.value.status)
        assertFalse(viewModel.state.value.playbackActive)
        assertEquals(HaloCenterIcon.Microphone, haloVisualSpec(viewModel.state.value).centerIcon)
        viewModel.close()
    }

    @Test
    fun newIncarnationPreservesOldPlaybackAndItsDrainCallback() {
        val audio = ControlledPlaybackAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            FakeConnection(),
            audio = audio,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 2))
        viewModel.onControl(ControlEvent.BurstStarted(OLD_BURST, 0))
        viewModel.onAudio(downlink(OLD_BURST, 0, 1))
        viewModel.onControl(testSealed(OLD_BURST, 0, 1, "complete"))
        awaitCondition { audio.drainCallbacks.size == 1 }

        viewModel.onReconnecting(1)
        viewModel.onControl(testSnapshot("ROOM1", 2, generation = 2, incarnation = "new-incarnation"))
        val stopsAfterReset = audio.stops
        audio.completeDrain(0)

        assertEquals(0, stopsAfterReset)
        assertEquals(SessionStatus.Ready, viewModel.state.value.status)
        assertTrue(audio.indicators.contains(AudioIndicator.ChannelFree))
        viewModel.close()
    }

    @Test
    fun newIncarnationInterruptsHeldPttAndRequiresANewPhysicalPress() {
        var request = 0
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            ptt = PttSession { "${++request}" },
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))

        viewModel.onReconnecting(1)
        viewModel.onControl(
            testSnapshot("ROOM1", 1, generation = 2, incarnation = "new-incarnation"),
        )

        assertTrue(audio.stopCaptureCount >= 1)
        assertFalse(audio.send(byteArrayOf(7)))
        assertEquals(listOf("1"), connection.requestIds)
        assertEquals(SessionStatus.Ready, viewModel.state.value.status)
        assertEquals(1, audio.indicators.count { it == AudioIndicator.TransmissionInterrupted })
        viewModel.pttUp()
        assertEquals(listOf("1"), connection.requestIds)
        viewModel.pttDown()
        assertEquals(listOf("1", "2"), connection.requestIds)
        viewModel.close()
    }

    @Test
    fun resumeRejectedInterruptsHeldPttAndRequiresANewPhysicalPress() {
        var request = 0
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            ptt = PttSession { "${++request}" },
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))

        viewModel.onReconnecting(1)
        viewModel.onControl(ControlEvent.ResumeRejected("expired"))
        viewModel.onControl(testSnapshot("ROOM1", 1, generation = 1))

        assertTrue(audio.stopCaptureCount >= 1)
        assertFalse(audio.send(byteArrayOf(7)))
        assertEquals(listOf("1"), connection.requestIds)
        assertEquals(SessionStatus.Ready, viewModel.state.value.status)
        assertEquals(1, audio.indicators.count { it == AudioIndicator.TransmissionInterrupted })
        viewModel.pttUp()
        assertEquals(listOf("1"), connection.requestIds)
        viewModel.pttDown()
        assertEquals(listOf("1", "2"), connection.requestIds)
        viewModel.close()
    }

    @Test
    fun rejectedPlaybackEnqueueRetriesTheSameFrameUntilAccepted() {
        val audio = ControlledPlaybackAudio().apply { acceptPlayback = false }
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            FakeConnection(),
            audio = audio,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 2))
        viewModel.onControl(ControlEvent.BurstStarted(OLD_BURST, 0))
        repeat(5) { sequence -> viewModel.onAudio(downlink(OLD_BURST, sequence.toLong(), 7)) }
        awaitCondition { audio.playAttempts.size >= 2 }
        val attempts = synchronized(audio.playAttempts) { audio.playAttempts.toList() }
        assertTrue(attempts.all { it.contentEquals(byteArrayOf(7)) })

        audio.acceptPlayback = true
        awaitCondition { audio.acceptedPackets.size == 5 }

        assertArrayEquals(byteArrayOf(7), audio.acceptedPackets.first())
        viewModel.close()
    }

    @Test
    fun bufferedPlaybackIsNotPacedAtTheNetworkFrameRate() {
        val audio = CapacityPlaybackAudio(reportQueuedFrames = false)
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            FakeConnection(),
            audio = audio,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 2))
        viewModel.onControl(ControlEvent.BurstStarted(OLD_BURST, 0))

        viewModel.onAudio(downlinkPackets(OLD_BURST, 0, 20))
        awaitCondition { audio.acceptedPackets.size == 20 }

        val acceptedAt = synchronized(audio.acceptedAtNanos) { audio.acceptedAtNanos.toList() }
        assertTrue(
            "playback was paced at the 20 ms network frame interval",
            acceptedAt.last() - acceptedAt.first() < 250_000_000L,
        )
        assertEquals((1..20).map { it.toByte() }, audio.acceptedPackets.map { it.single() })
        viewModel.close()
    }

    @Test
    fun bufferedPlaybackFillsAheadAndWaitsForCapacity() {
        val audio = CapacityPlaybackAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            FakeConnection(),
            audio = audio,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 2))
        viewModel.onControl(ControlEvent.BurstStarted(OLD_BURST, 0))

        viewModel.onAudio(downlinkPackets(OLD_BURST, 0, 6))
        awaitCondition { audio.acceptedPackets.size == 5 }

        scheduler.advanceTimeBy(30); scheduler.runCurrent()
        assertEquals(5, audio.acceptedPackets.size)
        assertEquals(5, audio.maxQueuedFrames.get())

        audio.consumeOne()
        awaitCondition { audio.acceptedPackets.size == 6 }
        assertEquals((1..6).map { it.toByte() }, audio.acceptedPackets.map { it.single() })
        viewModel.close()
    }

    @Test
    fun capacityPauseWaitsForConsumptionAndRetainsOriginalPrefix() {
        val connection = FakeConnection()
        val audio = ControlledPlaybackAudio().apply { acceptPlayback = false }
        val vm = makeViewModel(FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio)
        vm.setChannelCode("ROOM1"); vm.connect(); vm.onControl(testSnapshot("ROOM1", 2))
        fillReceiveFifo(vm)
        vm.onControl(testSealed(OLD_BURST, 0, 3000, "complete"))
        vm.onControl(ControlEvent.BurstStarted(NEW_BURST, 1))
        vm.onAudio(downlink(NEW_BURST, 0, 8))
        assertEquals(1, connection.pauses)
        assertEquals("intake_refused", vm.state.value.receiveFailure?.phase)
        assertEquals(NEW_BURST, vm.state.value.receiveFailure?.burstId)
        scheduler.advanceTimeBy(1000); scheduler.runCurrent()
        assertEquals(0, connection.resumes)
        audio.acceptPlayback = true
        awaitCondition { audio.acceptedPackets.size == 3000 }
        assertEquals(0, connection.resumes)
        audio.consumeOne(); scheduler.runCurrent()
        assertEquals(1, connection.resumes)
        assertTrue(audio.acceptedPackets.all { it.contentEquals(byteArrayOf(7)) })
        vm.close()
    }

    @Test
    fun newIncarnationDoesNotReturnDeviceCustodyCredits() {
        val connection = FakeConnection()
        val audio = ControlledPlaybackAudio()
        val vm = makeViewModel(FakeStore(DEFAULT_SERVER_ADDRESS), connection, audio)
        vm.setChannelCode("ROOM1"); vm.connect(); vm.onControl(testSnapshot("ROOM1", 2))
        fillReceiveFifo(vm); vm.onControl(testSealed(OLD_BURST, 0, 3000, "complete"))
        awaitCondition { audio.acceptedPackets.size == 3000 }
        vm.onControl(testSnapshot("ROOM1", 2, incarnation = "new-incarnation"))
        vm.onControl(ControlEvent.BurstStarted(NEW_BURST, 0)); vm.onAudio(downlink(NEW_BURST, 0, 8))
        assertEquals(1, connection.pauses)
        assertEquals(3000, audio.acceptedPackets.size)
        assertEquals(0, audio.stops)
        audio.consumeOne(); scheduler.runCurrent()
        assertEquals(1, connection.resumes)
        vm.close()
    }

    @Test
    fun payloadMismatchStopsAutomaticReplayUntilManualReconnect() {
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            ptt = PttSession { "1" },
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
        assertTrue(audio.send(byteArrayOf(7)))
        assertTrue(audio.send(byteArrayOf(8)))
        assertTrue(audio.send(byteArrayOf(9)))

        viewModel.onControl(ControlEvent.AudioRejected(OLD_BURST, 0, 3, "payload_mismatch"))
        scheduler.advanceTimeBy(100); scheduler.runCurrent()

        assertEquals(1, connection.connectCount)
        assertEquals(1, connection.disconnectCount)
        assertEquals(1, connection.audioMessages.size)
        assertEquals(SessionStatus.ConnectionError, viewModel.state.value.status)
        assertTrue(viewModel.state.value.uiError?.message.orEmpty().contains("protocol conflict"))

        viewModel.pttUp()
        assertEquals(SessionStatus.ConnectionError, viewModel.state.value.status)

        viewModel.reconnect()
        assertEquals(2, connection.connectCount)
        viewModel.close()
    }

    @Test
    fun serverConnectionChurnHasNoServiceIndicators() {
        var now = 0L
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            FakeConnection(),
            audio = audio,
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))

        now = 100
        viewModel.onReconnecting(1)
        now = 2_100
        viewModel.runSchedulerTickForTest()
        viewModel.onControl(testSnapshot("ROOM1", 1, generation = 2))

        assertTrue(audio.indicators.isEmpty())
        viewModel.close()
    }

    @Test
    fun busyAndEchoPlaybackDoNotStartBackgroundServerSounds() {
        var now = 0L
        val busyAudio = RecordingCaptureAudio()
        val busy = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            FakeConnection(),
            audio = busyAudio,
            ptt = PttSession { "1" },
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        busy.setChannelCode("ROOM1")
        busy.connect()
        busy.onControl(testSnapshot("ROOM1", 1))
        busy.pttDown()
        busy.onControl(ControlEvent.PttDenied("1", "channel_busy"))
        now = 100
        busy.onReconnecting(1)
        busy.pttUp()
        busy.onReconnecting(2)
        now = 2_100
        busy.runSchedulerTickForTest()
        assertFalse(busyAudio.indicators.contains(AudioIndicator.TransmissionInterrupted))
        busy.close()

        now = 0
        val echoAudio = ControlledPlaybackAudio()
        val echo = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            FakeConnection(),
            audio = echoAudio,
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        echo.connect(echo = true)
        echo.onControl(testSnapshot(ECHO_CHANNEL, 2))
        echo.onControl(ControlEvent.BurstStarted(OLD_BURST, 0))
        echo.onAudio(downlink(OLD_BURST, 0, 1))
        assertEquals(SessionStatus.PlayingEcho, echo.state.value.status)
        now = 100
        echo.onReconnecting(1)
        echo.onReconnecting(2)
        now = 2_100
        echo.runSchedulerTickForTest()
        assertFalse(echoAudio.indicators.contains(AudioIndicator.TransmissionInterrupted))
        echo.close()
    }

    @Test
    fun repeatedReconnectAttemptsDoNotExtendFrozenLease() {
        var now = 0L
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            ptt = PttSession { "1" },
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))

        now = 100
        viewModel.onReconnecting(1)
        now = 1_900
        viewModel.onReconnecting(2)
        now = 2_000
        viewModel.runSchedulerTickForTest()
        assertFalse(connection.finishedBursts.any { it.first == OLD_BURST })

        now = 2_001
        viewModel.runSchedulerTickForTest()
        assertTrue(connection.finishedBursts.any { it.first == OLD_BURST })

        assertTrue(audio.indicators.contains(AudioIndicator.TransmissionInterrupted))
        assertEquals(SessionStatus.Reconnecting, viewModel.state.value.status)
        viewModel.close()
    }

    @Test
    fun connectionErrorDoesNotExtendFrozenLease() {
        var now = 0L
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = RecordingCaptureAudio(),
            ptt = PttSession { "1" },
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))

        now = 100
        viewModel.onConnectionError()
        now = 1_900
        viewModel.onReconnecting(1)
        now = 2_000
        viewModel.runSchedulerTickForTest()
        assertFalse(connection.finishedBursts.any { it.first == OLD_BURST })

        now = 2_001
        viewModel.runSchedulerTickForTest()
        assertTrue(connection.finishedBursts.any { it.first == OLD_BURST })
        viewModel.close()
    }

    @Test
    fun manualSameTargetReconnectDoesNotExtendFrozenLease() {
        var now = 0L
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = RecordingCaptureAudio(),
            ptt = PttSession { "1" },
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))

        now = 100
        viewModel.reconnect()
        now = 2_000
        viewModel.runSchedulerTickForTest()
        assertFalse(connection.finishedBursts.any { it.first == OLD_BURST })

        now = 2_001
        viewModel.runSchedulerTickForTest()
        assertTrue(connection.finishedBursts.any { it.first == OLD_BURST })
        viewModel.close()
    }

    @Test
    fun stableCaptureStopsAtAbsoluteSixtySecondBurstLimit() {
        var now = 0L
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            ptt = PttSession { "1" },
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 60_000))
        now = 60_000
        viewModel.runSchedulerTickForTest()
        assertFalse(connection.finishedBursts.any { it.first == OLD_BURST })

        now = 60_001
        viewModel.runSchedulerTickForTest()
        assertTrue(connection.finishedBursts.any { it.first == OLD_BURST })

        assertTrue(audio.indicators.contains(AudioIndicator.TransmissionInterrupted))
        assertEquals(SessionStatus.Releasing, viewModel.state.value.status)
        viewModel.close()
    }

    @Test
    fun oldBurstDeadlineCannotStopTheNextBurst() {
        var now = 0L
        var request = 0
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            ptt = PttSession { "${++request}" },
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
        viewModel.pttUp()
        viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "complete", 0))

        now = 100
        viewModel.pttDown()
        viewModel.onControl(testGrant("2", NEW_BURST, 1, 60_000).copy(grantedAtMs = 100, leaseExpiresAtMs = 60_100, burstDeadlineMs = 60_100))
        now = 60_000
        viewModel.runSchedulerTickForTest()

        assertFalse(connection.finishedBursts.any { it.first == NEW_BURST })
        assertEquals(SessionStatus.Transmitting, viewModel.state.value.status)
        viewModel.close()
    }

    @Test
    fun clearedOfflineDeadlineCannotStopTheNextBurst() {
        var now = 0L
        var request = 0
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            ptt = PttSession { "${++request}" },
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))

        now = 100
        viewModel.onReconnecting(1)
        viewModel.onControl(
            testSnapshot(
                "ROOM1",
                1,
                generation = 2,
                floor = testFloor(OLD_BURST, 0, owned = true),
            ),
        )
        viewModel.pttUp()
        viewModel.onControl(testEnded(OLD_BURST, 0, "sealed", "complete", 0))

        now = 200
        viewModel.pttDown()
        viewModel.onControl(testGrant("2", NEW_BURST, 1, 6_000).copy(grantedAtMs = 200, burstDeadlineMs = 60_200))
        now = 5_100
        viewModel.runSchedulerTickForTest()

        assertFalse(connection.finishedBursts.any { it.first == NEW_BURST })
        assertEquals(SessionStatus.Transmitting, viewModel.state.value.status)
        viewModel.close()
    }

    @Test
    fun deferredPttExpiresExactlyAtFiveSeconds() {
        var now = 0L
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")

        assertTrue(viewModel.pttDown())
        assertTrue(viewModel.state.value.pendingPtt)
        assertEquals(PttNoticeKind.Queued, viewModel.state.value.pttNotice?.kind)
        assertEquals(1, audio.queuedCueStarts)

        now = 4_999
        viewModel.runSchedulerTickForTest()
        assertTrue(viewModel.state.value.pendingPtt)
        assertFalse(audio.indicators.contains(AudioIndicator.PttRejected))

        now = 5_000
        viewModel.runSchedulerTickForTest()
        assertFalse(viewModel.state.value.pendingPtt)
        assertEquals(PttNoticeKind.Rejected, viewModel.state.value.pttNotice?.kind)
        assertEquals(1, audio.indicators.count { it == AudioIndicator.PttRejected })
        assertTrue(audio.queuedCueStops >= 1)

        viewModel.onControl(testSnapshot("ROOM1", 1))
        assertEquals(0, connection.requestCount)
        viewModel.close()
    }

    @Test
    fun deferredPttGrantPathCancelsQueueDeadlineWithoutRejection() {
        var now = 0L
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            ptt = PttSession { "1" },
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.pttDown()

        now = 800
        viewModel.onControl(testSnapshot("ROOM1", 1))
        assertEquals(1, connection.requestCount)
        assertNull(viewModel.state.value.pttNotice)

        viewModel.onControl(testGrant("1", OLD_BURST, 0, 2_000))
        assertNull(viewModel.state.value.pttNotice)
        now = 5_000
        viewModel.runSchedulerTickForTest()
        assertFalse(audio.indicators.contains(AudioIndicator.PttRejected))
        viewModel.pttUp()
        viewModel.close()
    }

    @Test
    fun releasingDeferredPttCancelsQueueWithoutRejection() {
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            FakeConnection(),
            audio = audio,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.pttDown()

        viewModel.pttUp()

        assertFalse(viewModel.state.value.pendingPtt)
        assertNull(viewModel.state.value.pttNotice)
        assertFalse(audio.indicators.contains(AudioIndicator.PttRejected))
        assertTrue(audio.queuedCueStops >= 1)
        viewModel.close()
    }

    @Test
    fun disconnectCancelsDeferredPttWithoutLateRequestOrRejection() {
        var now = 0L
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.pttDown()

        viewModel.disconnect()
        now = 6_000
        viewModel.runSchedulerTickForTest()

        assertFalse(viewModel.state.value.pendingPtt)
        assertNull(viewModel.state.value.pttNotice)
        assertEquals(0, connection.requestCount)
        assertFalse(audio.indicators.contains(AudioIndicator.PttRejected))
        assertTrue(audio.queuedCueStops >= 1)
        viewModel.close()
    }

    @Test
    fun channelChangeCancelsDeferredPttWithoutLateRequestOrRejection() {
        var now = 0L
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.pttDown()

        assertTrue(viewModel.applyChannelCode("ROOM2"))
        now = 6_000
        viewModel.runSchedulerTickForTest()
        viewModel.onControl(testSnapshot("ROOM2", 1, incarnation = "room2-incarnation"))

        assertFalse(viewModel.state.value.pendingPtt)
        assertNull(viewModel.state.value.pttNotice)
        assertEquals(0, connection.requestCount)
        assertFalse(audio.indicators.contains(AudioIndicator.PttRejected))
        assertTrue(audio.queuedCueStops >= 1)
        viewModel.close()
    }

    @Test
    fun serverChangeCancelsDeferredPttWithoutLateRequestOrRejection() {
        var now = 0L
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.pttDown()

        assertTrue(viewModel.applySettings("wss://other.example", "10"))
        now = 6_000
        viewModel.runSchedulerTickForTest()
        viewModel.onControl(testSnapshot("ROOM1", 1, incarnation = "new-server"))

        assertFalse(viewModel.state.value.pendingPtt)
        assertNull(viewModel.state.value.pttNotice)
        assertEquals(0, connection.requestCount)
        assertFalse(audio.indicators.contains(AudioIndicator.PttRejected))
        assertTrue(audio.queuedCueStops >= 1)
        viewModel.close()
    }

    @Test
    fun newServerIncarnationCancelsDeferredPttWithoutLateRequestOrRejection() {
        var now = 0L
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1, incarnation = "old-server"))
        viewModel.onReconnecting(1)
        viewModel.pttDown()

        viewModel.onControl(
            testSnapshot("ROOM1", 1, generation = 2, incarnation = "new-server"),
        )
        now = 6_000
        viewModel.runSchedulerTickForTest()

        assertFalse(viewModel.state.value.pendingPtt)
        assertNull(viewModel.state.value.pttNotice)
        assertEquals(0, connection.requestCount)
        assertFalse(audio.indicators.contains(AudioIndicator.PttRejected))
        assertTrue(audio.queuedCueStops >= 1)
        viewModel.close()
    }

    @Test
    fun finalConnectionErrorRejectsDeferredPttExactlyOnce() {
        var now = 0L
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            diagnostics = Diagnostics { now },
            nowMs = { now },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.pttDown()

        viewModel.onConnectionError()
        now = 6_000
        viewModel.runSchedulerTickForTest()
        viewModel.onControl(testSnapshot("ROOM1", 1))

        assertFalse(viewModel.state.value.pendingPtt)
        assertEquals(PttNoticeKind.Rejected, viewModel.state.value.pttNotice?.kind)
        assertTrue(viewModel.state.value.pttNotice?.message.orEmpty().contains("press PTT again"))
        assertEquals(1, audio.indicators.count { it == AudioIndicator.PttRejected })
        assertEquals(0, connection.requestCount)
        assertTrue(audio.queuedCueStops >= 1)
        viewModel.close()
    }

    @Test
    fun stalePttNoticeConsumptionCannotClearNewerNotice() {
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            FakeConnection(),
            diagnostics = Diagnostics { 0 },
        )
        viewModel.playPttRejected("First rejection")
        val staleId = requireNotNull(viewModel.state.value.pttNotice).id
        viewModel.playPttRejected("Second rejection")

        viewModel.consumePttNotice(staleId)

        assertEquals("Second rejection", viewModel.state.value.pttNotice?.message)
        viewModel.close()
    }

    @Test
    fun pttPreservesOrdinaryDrainingTail() {
        val connection = FakeConnection()
        val audio = ControlledPlaybackAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            ptt = PttSession { "1" },
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.onControl(ControlEvent.BurstStarted(OLD_BURST, 0))
        viewModel.onAudio(downlink(OLD_BURST, 0, 1))
        viewModel.onControl(testSealed(OLD_BURST, 0, 1, "complete"))
        awaitCondition { audio.drainCallbacks.size == 1 }
        assertFalse(viewModel.state.value.playbackInterruptible)

        assertTrue(viewModel.pttDown())

        assertEquals(0, audio.interrupts)
        assertEquals(0, connection.requestCount)
        assertEquals(SessionStatus.Busy, viewModel.state.value.status)
        audio.completeDrain(0)
        assertEquals(0, connection.requestCount)
        assertEquals(0, audio.interrupts)
        viewModel.pttUp()
        viewModel.close()
    }

    @Test
    fun pttPreservesEchoTailAndRejectsActiveEchoBurst() {
        val activeConnection = FakeConnection()
        val activeAudio = ControlledPlaybackAudio()
        val active = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            activeConnection,
            audio = activeAudio,
            diagnostics = Diagnostics { 0 },
        )
        active.connect(echo = true)
        active.onControl(testSnapshot(ECHO_CHANNEL, 2))
        active.onControl(ControlEvent.BurstStarted(OLD_BURST, 0))
        active.onAudio(downlink(OLD_BURST, 0, 1))

        assertFalse(active.pttDown())
        assertEquals(0, activeAudio.interrupts)
        assertEquals(0, activeConnection.requestCount)
        assertEquals(PttNoticeKind.Rejected, active.state.value.pttNotice?.kind)
        active.pttUp()
        active.close()

        val drainingConnection = FakeConnection()
        val drainingAudio = ControlledPlaybackAudio()
        val draining = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            drainingConnection,
            audio = drainingAudio,
            ptt = PttSession { "1" },
            diagnostics = Diagnostics { 0 },
        )
        draining.connect(echo = true)
        draining.onControl(testSnapshot(ECHO_CHANNEL, 2))
        draining.onControl(ControlEvent.BurstStarted(NEW_BURST, 0))
        draining.onAudio(downlink(NEW_BURST, 0, 2))
        draining.onControl(testSealed(NEW_BURST, 0, 1, "complete"))
        awaitCondition { drainingAudio.drainCallbacks.size == 1 }

        assertFalse(draining.pttDown())
        assertEquals(0, drainingAudio.interrupts)
        assertEquals(0, drainingConnection.requestCount)
        drainingAudio.completeDrain(0)
        assertEquals(0, drainingAudio.interrupts)
        draining.pttUp()
        draining.close()
    }

    @Test
    fun pttSwitchesChannelAndWaitsForJoin() {
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.setChannelCode("room2")

        assertTrue(viewModel.pttDown())

        assertEquals("ROOM2", viewModel.state.value.channelCode)
        assertEquals("ROOM2", viewModel.state.value.currentChannel)
        assertTrue(viewModel.state.value.pendingPtt)
        assertEquals(0, connection.requestCount)
        assertEquals(2, connection.connectCount)
        assertEquals(1, connection.disconnectCount)
        assertEquals(1, audio.indicators.count { it == AudioIndicator.PttQueued })

        viewModel.onControl(testSnapshot("ROOM2", 1, incarnation = "room2-incarnation"))
        assertFalse(viewModel.state.value.pendingPtt)
        assertEquals(1, connection.requestCount)
        viewModel.pttUp()
        viewModel.close()
    }

    @Test
    fun releaseBeforeJoinCancelsPendingPtt() {
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")

        assertTrue(viewModel.pttDown())
        assertTrue(viewModel.state.value.pendingPtt)
        viewModel.pttUp()
        viewModel.onControl(testSnapshot("ROOM1", 1))

        assertFalse(viewModel.state.value.pendingPtt)
        assertEquals(0, connection.requestCount)
        viewModel.close()
    }

    @Test
    fun invalidFrequencyIsRejectedAndReconnectPreservesPttHold() {
        val connection = FakeConnection()
        val audio = RecordingCaptureAudio()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            audio = audio,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("")

        assertFalse(viewModel.pttDown())
        assertEquals(UiErrorTarget.Frequency, viewModel.state.value.uiError?.target)
        assertEquals(listOf(AudioIndicator.PttRejected), audio.indicators)

        viewModel.setChannelCode("ROOM1")
        assertTrue(viewModel.pttDown())
        viewModel.onReconnecting(1)

        assertTrue(viewModel.state.value.pendingPtt)
        assertNull(viewModel.state.value.pttError)
        assertEquals(0, connection.requestCount)
        viewModel.close()
    }
    @Test
    fun deniedPttPublishesPersistentPttNotice() {
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))

        assertTrue(viewModel.pttDown())
        val requestId = connection.requestIds.single()
        viewModel.onControl(ControlEvent.PttDenied(requestId, "channel_busy"))

        assertEquals(SessionStatus.Busy, viewModel.state.value.status)
        assertEquals("Channel busy", viewModel.state.value.pttError)
        assertNull(viewModel.state.value.uiError)
        assertEquals(PttNoticeKind.Rejected, viewModel.state.value.pttNotice?.kind)
        assertTrue(viewModel.state.value.pttNotice?.message.orEmpty().contains("press PTT again"))
        assertEquals(HaloCenterIcon.MicrophoneOff, haloVisualSpec(viewModel.state.value).centerIcon)
        viewModel.pttUp()
        assertNull(viewModel.state.value.pttError)
        assertEquals(HaloCenterIcon.Microphone, haloVisualSpec(viewModel.state.value).centerIcon)
        viewModel.close()
    }

    @Test
    fun busyHoldDoesNotRequestFloorAfterReconnect() {
        var request = 0
        val connection = FakeConnection()
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            connection,
            ptt = PttSession { "${++request}" },
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.pttDown()
        viewModel.onControl(ControlEvent.PttDenied("1", "channel_busy"))

        viewModel.onReconnecting(1)
        viewModel.onControl(testSnapshot("ROOM1", 1, generation = 2))

        assertEquals(listOf("1"), connection.requestIds)
        assertEquals(SessionStatus.Ready, viewModel.state.value.status)
        viewModel.pttUp()
        viewModel.pttDown()
        assertEquals(listOf("1", "2"), connection.requestIds)
        viewModel.close()
    }
    @Test
    fun participantCountUpdatesAndResetsAcrossConnectionChanges() {
        val viewModel = makeViewModel(
            FakeStore(DEFAULT_SERVER_ADDRESS),
            FakeConnection(),
            diagnostics = Diagnostics { 0 },
        )
        viewModel.setChannelCode("ROOM1")
        viewModel.connect()
        viewModel.onControl(testSnapshot("ROOM1", 1))

        assertEquals(1, viewModel.state.value.participantCount)
        viewModel.onControl(ControlEvent.ChannelState(1, 3, 0, null))
        assertEquals(3, viewModel.state.value.participantCount)

        viewModel.onConnectionDisconnected("closed")
        assertNull(viewModel.state.value.participantCount)
        viewModel.onControl(ControlEvent.ChannelState(2, 2, 0, null))
        viewModel.onControl(ControlEvent.ChannelState(1, 99, 0, null))
        assertEquals(2, viewModel.state.value.participantCount)
        viewModel.onReconnecting(1)
        assertNull(viewModel.state.value.participantCount)

        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.onControl(ControlEvent.ChannelState(1, 2, 0, null))
        assertTrue(viewModel.applySettings("wss://other.example", "10"))
        assertNull(viewModel.state.value.participantCount)

        viewModel.onControl(testSnapshot("ROOM1", 1))
        viewModel.onControl(ControlEvent.ChannelState(1, 2, 0, null))
        assertTrue(viewModel.applyChannelCode(ECHO_CHANNEL))
        assertNull(viewModel.state.value.participantCount)
        viewModel.onControl(testSnapshot(ECHO_CHANNEL, 1))
        assertEquals(1, viewModel.state.value.participantCount)
        viewModel.close()
    }

    @Test
    fun participantCountTextOnlyDescribesAppliedConnectedFrequency() {
        val connected = ChannelUiState(
            channelCode = "ROOM1",
            currentChannel = "ROOM1",
            participantCount = 4,
            status = SessionStatus.Ready,
        )

        assertEquals("4", participantCountText(connected, "ROOM1"))
        assertEquals("—", participantCountText(connected, "ROOM2"))
        assertEquals(
            "—",
            participantCountText(connected.copy(status = SessionStatus.Reconnecting), "ROOM1"),
        )
        assertEquals("—", participantCountText(connected.copy(currentChannel = null), "ROOM1"))
        assertEquals(
            "4",
            participantCountText(
                connected.copy(channelCode = ECHO_CHANNEL, currentChannel = ECHO_CHANNEL),
                ECHO_CHANNEL,
            ),
        )
    }

    @Test
    fun echoUsesOrdinaryFloorAdmissionWithoutBotReadiness() {
        val connection = FakeConnection()
        val vm = makeViewModel(FakeStore(DEFAULT_SERVER_ADDRESS, loadedChannel = ECHO_CHANNEL), connection)
        vm.connect(); vm.onControl(testSnapshot(ECHO_CHANNEL, 1))
        assertEquals(SessionStatus.Ready, vm.state.value.status)
        assertTrue(vm.pttDown()); assertEquals(1, connection.requestCount)
        vm.close()
    }

    @Test
    fun buildsSeparateUserIndicators() {
        assertEquals(
            "Connected",
            networkIndicator(SessionStatus.Ready),
        )
        assertEquals(
            "Offline",
            networkIndicator(SessionStatus.ConnectionError),
        )
        assertEquals(
            "Connected",
            headsetIndicator("BM008: connected"),
        )
        assertEquals(
            "Unavailable",
            AudioRouteStatus.Unavailable.label,
        )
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

    private class DeferredCaptureStopAudio : AudioGate {
        private var stopCallback: (() -> Unit)? = null
        private var sender: ((ByteArray) -> Boolean)? = null
        val indicators = mutableListOf<AudioIndicator>()
        override fun start(sender: (ByteArray) -> Boolean) { this.sender = sender }
        override fun stopCapture(onStopped: () -> Unit) {
            stopCallback = onStopped
        }
        override fun stop(onStopped: () -> Unit) = onStopped()
        override fun play(burstId: String, message: ByteArray) = true
        fun completeStop() = requireNotNull(stopCallback).invoke()
        fun send(packet: ByteArray): Boolean = requireNotNull(sender).invoke(packet)
        override fun playIndicator(indicator: AudioIndicator, onComplete: () -> Unit) {
            indicators += indicator
            onComplete()
        }
    }

    private class RecordingCaptureAudio : AudioGate {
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

    private class ControlledPlaybackAudio : AudioGate {
        @Volatile var acceptPlayback = true
        var playbackStarts = 0
        var stops = 0
        var interrupts = 0
        val playAttempts = Collections.synchronizedList(mutableListOf<ByteArray>())
        val acceptedPackets = Collections.synchronizedList(mutableListOf<ByteArray>())
        val acceptedBurstIds = Collections.synchronizedList(mutableListOf<String>())
        val acceptedLosses = Collections.synchronizedList(mutableListOf<Pair<String, Int>>())
        val drainCallbacks = Collections.synchronizedList(mutableListOf<() -> Unit>())
        val indicators = Collections.synchronizedList(mutableListOf<AudioIndicator>())

        override fun stopCapture(onStopped: () -> Unit) = onStopped()
        override fun start(sender: (ByteArray) -> Boolean) = Unit
        override fun stop(onStopped: () -> Unit) {
            stops += 1
            onStopped()
        }
        override fun play(burstId: String, message: ByteArray): Boolean {
            playAttempts += message.copyOf()
            if (acceptPlayback) {
                acceptedBurstIds += burstId
                acceptedPackets += message.copyOf()
            }
            return acceptPlayback
        }
        override fun playLoss(burstId: String, frameCount: Int): Boolean {
            if (acceptPlayback) acceptedLosses += burstId to frameCount
            return acceptPlayback
        }
        override fun incomingTransmissionStarted() {
            playbackStarts += 1
        }
        override fun incomingTransmissionEnded(onPlaybackDrained: () -> Unit) {
            drainCallbacks += onPlaybackDrained
        }
        override fun interruptIncomingPlayback() {
            interrupts += 1
        }
        override fun playIndicator(indicator: AudioIndicator, onComplete: () -> Unit) {
            indicators += indicator
            onComplete()
        }

        private val consumedFrames = mutableListOf<() -> Unit>()
        override fun play(burstId: String, message: ByteArray, consumed: () -> Unit, lost: (String) -> Unit): Boolean {
            val accepted = play(burstId, message)
            if (accepted) consumedFrames += consumed
            return accepted
        }
        fun consumeOne() = consumedFrames.removeAt(0).invoke()
        fun completeDrain(index: Int) {
            consumedFrames.toList().forEach { it() }; consumedFrames.clear()
            drainCallbacks[index].invoke()
        }
    }

    private inner class CapacityPlaybackAudio(
        private val reportQueuedFrames: Boolean = true,
    ) : AudioGate {
        val acceptedPackets = Collections.synchronizedList(mutableListOf<ByteArray>())
        val acceptedAtNanos = Collections.synchronizedList(mutableListOf<Long>())
        val maxQueuedFrames = AtomicInteger()
        private val queuedFrames = AtomicInteger()

        override fun start(sender: (ByteArray) -> Boolean) = Unit
        override fun stop(onStopped: () -> Unit) = onStopped()
        override fun play(burstId: String, message: ByteArray): Boolean {
            val queued = queuedFrames.incrementAndGet()
            maxQueuedFrames.accumulateAndGet(queued) { current, candidate ->
                maxOf(current, candidate)
            }
            acceptedPackets += message.copyOf()
            acceptedAtNanos += scheduler.currentTime * 1_000_000
            return true
        }
        override fun playbackQueuedFrames(): Int = if (reportQueuedFrames) queuedFrames.get() else 0
        override fun playbackBacklogEmpty(): Boolean = queuedFrames.get() == 0

        private val consumedFrames = ArrayDeque<() -> Unit>()
        override fun play(burstId: String, message: ByteArray, consumed: () -> Unit, lost: (String) -> Unit): Boolean {
            val accepted = play(burstId, message)
            if (accepted) consumedFrames.addLast(consumed)
            return accepted
        }
        fun consumeOne() {
            consumedFrames.removeFirst().invoke()
            check(queuedFrames.decrementAndGet() >= 0)
        }
    }

    private class FakeConnection : ConnectionClient {
        var address: String? = null
        var channel: String? = null
        var pauses = 0
        var resumes = 0
        override fun pauseIntake() { pauses++ }
        override fun resumeIntake() { resumes++ }
        override fun skipAudio(burstId: String, nextSequence: Long): Boolean { transportEvents += "skip"; return true }
        var connectCount = 0
        var disconnectCount = 0
        var requestCount = 0
        var releaseCount = 0
        @Volatile var acceptFinish = true
        val pttEvents = Collections.synchronizedList(mutableListOf<String>())
        val requestIds = mutableListOf<String>()
        val releaseIds = mutableListOf<String>()
        val finishedBursts = mutableListOf<Pair<String, Long>>()
        val audioMessages = Collections.synchronizedList(mutableListOf<ByteArray>())
        val transportEvents = Collections.synchronizedList(mutableListOf<String>())
        var beforeAudioSend: () -> Unit = {}
        override fun sendAudio(message: ByteArray, maySend: () -> Boolean): Boolean {
            beforeAudioSend()
            return maySend() && sendAudio(message)
        }
        override fun connect(address: String, channel: String, listener: ConnectionListener) {
            this.address = address
            this.channel = channel
            connectCount++
        }
        override fun requestPtt(requestId: String): Boolean {
            requestCount++
            requestIds += requestId
            pttEvents += "request"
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

private fun downlink(burstId: String, sequence: Long, value: Byte): ByteArray = AudioFrameCodec.encode(
    testEnvelope(MediaDirection.Downlink, burstId, sequence, listOf(byteArrayOf(value))),
)

private fun downlinkFrames(
    burstId: String,
    sequence: Long,
    count: Int,
    value: Byte,
): ByteArray = AudioFrameCodec.encode(
    testEnvelope(
        MediaDirection.Downlink,
        burstId,
        sequence,
        List(count) { byteArrayOf(value) },
    ),
)

private fun downlinkPackets(burstId: String, sequence: Long, count: Int): ByteArray =
    AudioFrameCodec.encode(
        testEnvelope(
            MediaDirection.Downlink,
            burstId,
            sequence,
            List(count) { byteArrayOf((it + 1).toByte()) },
        ),
    )

private fun fillReceiveFifo(viewModel: ChannelViewModel) {
    viewModel.onControl(ControlEvent.BurstStarted(OLD_BURST, 0))
    repeat(60) { batch ->
        viewModel.onAudio(downlinkFrames(OLD_BURST, batch * 50L, 50, 7))
    }
}
