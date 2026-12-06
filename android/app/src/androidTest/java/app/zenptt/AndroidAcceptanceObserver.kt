package app.zenptt

import android.Manifest
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.ServiceConnection
import android.net.LocalServerSocket
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioTrack
import android.system.Os
import android.system.OsConstants
import android.system.StructPollfd
import android.os.IBinder
import android.os.Process
import android.os.SystemClock
import android.util.Base64
import androidx.test.core.app.ActivityScenario
import androidx.test.platform.app.InstrumentationRegistry
import java.io.ByteArrayOutputStream
import java.io.InputStream
import java.io.EOFException
import java.io.IOException
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference
import java.util.concurrent.CopyOnWriteArrayList
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.math.PI
import kotlin.math.sin
import kotlin.math.roundToInt
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import kotlinx.serialization.json.*

// Explicit external fixture for one owned emulator. Snapshot export remains the
// separate no-start adapter; this controller starts the real foreground service.
internal object AndroidAcceptanceObserver {
    private val TEST_SERVER_ADDRESSES = setOf(
        "ws://127.0.0.1:18080", "ws://127.0.0.1:18082", "ws://10.0.2.2:18080"
    )
    private const val SUSPEND_CONTROL_TIMEOUT_MS = 120_000L
    private const val CAPACITY_CONTROL_IDLE_TIMEOUT_MS = 60_000
    private const val PCM_PART_BYTES = 8 * 1024
    fun control() = runBlocking {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        val arguments = InstrumentationRegistry.getArguments()
        val job = requireNotNull(arguments.getString("acceptanceJob"))
        val room = requireNotNull(arguments.getString("acceptanceChannel"))
        val build = requireNotNull(arguments.getString("acceptanceBuild"))
        require(build.matches(Regex("[a-f0-9]{64}")))
        require(job.matches(Regex("[a-f0-9]{32}")))
        val profile = arguments.getString("acceptanceProfile") ?: "observer"
        require(profile in setOf("observer", "custody", "socket-writes", "functional"))
        val functional = profile == "functional"
        require(room.matches(Regex("ACCEPT\\.[A-F0-9]{32}")) || (functional && room == "ECHO"))
        val keepOutputActive = arguments.getString("acceptanceOutput") == "continuous-silence"
        require(!keepOutputActive || functional)
        val observeCues = functional && arguments.getString("acceptanceCues") == "true"
        val cueLog = CopyOnWriteArrayList<CueObservation>()
        val microphoneInput = functional && arguments.getString("acceptanceInput") == "microphone"
        require(!functional || arguments.getString("acceptanceInput") in setOf(null, "controlled", "microphone"))
        val sourceFrames = if (functional && !microphoneInput) 6 else TestAudioSignal.FRAMES
        val custodyCase = if (profile == "custody") requireNotNull(arguments.getString("acceptanceCase")) else null
        val suspendCase = profile == "observer" && arguments.getString("acceptanceCase") == "held-suspend"
        require(profile == "custody" || arguments.getString("acceptanceCase") == null || suspendCase)
        require(custodyCase == null || custodyCase in setOf("late-replay-reset", "capacity-recovery", "incarnation-fifo"))
        val address = testServerAddress()
        require(address in TEST_SERVER_ADDRESSES)
        val context = instrumentation.targetContext
        instrumentation.uiAutomation.grantRuntimePermission(context.packageName, Manifest.permission.RECORD_AUDIO)
        instrumentation.uiAutomation.grantRuntimePermission(context.packageName, Manifest.permission.BLUETOOTH_CONNECT)
        instrumentation.uiAutomation.grantRuntimePermission(context.packageName, Manifest.permission.ACCESS_LOCAL_NETWORK)
        instrumentation.uiAutomation.grantRuntimePermission(context.packageName, Manifest.permission.POST_NOTIFICATIONS)
        val connected = CountDownLatch(1)
        var service: PttForegroundService? = null
        val binding = object : ServiceConnection {
            override fun onServiceConnected(name: ComponentName, binder: IBinder) {
                service = (binder as PttForegroundService.LocalBinder).service
                connected.countDown()
            }
            override fun onServiceDisconnected(name: ComponentName) = Unit
        }
        var activity: ActivityScenario<MainActivity>? = null
        var bound = false
        var pipeline: AudioPipeline? = null
        var capture: ProtocolV5CaptureObserver? = null
        var outputSilence: AudioTrack? = null
        val completedChannelFreeCues = AtomicInteger()
        val releaseTail = AtomicReference(CountDownLatch(0))
        val holdNextPublicQueue = AtomicBoolean(false)
        val publicQueueEntered = CountDownLatch(1)
        val releasePublicQueue = CountDownLatch(1)
        val publicQueueFailure = AtomicReference<String?>()
        var restorePublicListener: (() -> Unit)? = null
        var restoreModeListener: (() -> Unit)? = null
        val observedMode = AtomicInteger(AudioManager.MODE_CURRENT)
        val playbackArmed = AtomicBoolean(false)
        val playbackEntered = AtomicBoolean(false)
        val playbackRelease = CompletableDeferred<Unit>()
        var primaryFailure: Throwable? = null
        try {
            val audioManager = context.getSystemService(AudioManager::class.java)
            val modeListener = AudioManager.OnModeChangedListener { mode ->
                observedMode.set(mode)
                V5CaptureTrace.emit("audio_mode_changed") { mapOf("mode" to mode) }
            }
            audioManager.addOnModeChangedListener({ command -> command.run() }, modeListener)
            restoreModeListener = { audioManager.removeOnModeChangedListener(modeListener) }
            bound = context.bindService(Intent(context, PttForegroundService::class.java), binding, Context.BIND_AUTO_CREATE)
            check(bound)
            check(connected.await(5, TimeUnit.SECONDS))
            val actual = requireNotNull(service)
            check(actual.state.value.currentChannel == null) { "Fixture requires an idle owned service" }
            val audio = ownField(actual, "audio") as AudioPipeline
            pipeline = audio
            if (keepOutputActive) {
                // Keep the emulator mixer active across voice and cue transitions.
                // An all-zero track cannot contribute to the tested signal.
                val silence = silenceTrack()
                outputSilence = silence
                withTimeout(5_000) {
                    while (silence.playbackHeadPosition == 0) delay(10)
                }
            }
            if (functional) audio.observeCues {
                if (observeCues && cueLog.size < 256) cueLog.add(it)
                if (it.indicator == AudioIndicator.ChannelFree && it.phase == CuePhase.Ended) {
                    completedChannelFreeCues.incrementAndGet()
                }
            }
            val model = ownField(actual, "session") as ChannelViewModel
            val diagnostics = ownField(model, "diagnosticSession") as DiagnosticSession
            val wire = AndroidPublicSocketObserver()
            val client = ownField(model, "connection") as ZenWebSocketClient
            val socketWrites = if (profile == "socket-writes") AndroidSocketWriteObserver() else null
            wire.install(client, socketWrites)
            val observer = AndroidPresentationObserver(audio, custodyTrial = custodyCase != null,
                measurePresentation = !functional)
            audio.observePlayback(observer::observe)
            audio.observeLifecycle { observation ->
                if (observation == AudioLifecycleObservation.CaptureStarting) {
                    val enteredAt = SystemClock.elapsedRealtimeNanos()
                    V5CaptureTrace.emit("capture_starting") { mapOf("entered_elapsed_ns" to enteredAt) }
                }
            }
            audio.observeDiagnostics { message ->
                if (message.startsWith("capture route ") ||
                    message.startsWith("capture warmed_up ") ||
                    message.startsWith("grant_tone ") ||
                    message == "capture granted buffered=0" ||
                    message.startsWith("playback prepared ") ||
                    message.startsWith("playback drain ") ||
                    message.startsWith("playback underrun ")) {
                    val phase = if (message.startsWith("playback ")) "playback_phase" else "capture_phase"
                    V5CaptureTrace.emit(phase) { mapOf("message" to message) }
                }
            }
            val enteredFrames = AtomicInteger()
            val source = AtomicReference<ByteArray?>()
            val captureFailure = AtomicReference<String?>()
            val microphonePcm = CopyOnWriteArrayList<ByteArray>()
            val encoderPcm = CopyOnWriteArrayList<ByteArray>()
            audio.beforeCaptureEncode { pcm ->
                val original = requireNotNull(source.get()) { "Capture was not prepared" }
                val frame = enteredFrames.getAndIncrement()
                if (frame !in 0 until sourceFrames) {
                    captureFailure.set("unexpected_capture_frame")
                    error("Unexpected capture after controlled tail")
                }
                if (functional) microphonePcm.add(pcm.copyOf())
                if (!microphoneInput) original.copyInto(pcm, 0, frame * pcm.size, (frame + 1) * pcm.size)
                if (functional) encoderPcm.add(pcm.copyOf())
                if (frame == sourceFrames - 1 && !releaseTail.get().await(5, TimeUnit.SECONDS)) {
                    captureFailure.set("capture_tail_barrier_timeout")
                    error("Capture tail barrier expired")
                }
            }
            actual.setHeadsetSettings(app.zenptt.headset.HeadsetSettings())
            check(actual.applySettings(address, "10"))
            actual.setChannelCode(room)
            // MainActivity auto-connects its saved nonempty channel on binding.
            // Install observers/configure the owned service before that UI path runs.
            activity = ActivityScenario.launch(MainActivity::class.java)
            withTimeout(15_000) {
                actual.state.first { it.status == SessionStatus.Ready && it.currentChannel == room }
            }
            var sequence = 0
            var stopped = false
            var reconnectDeadline: Long? = null
            var recoveries = 0
            var connections = 0
            val deadline = SystemClock.elapsedRealtime() + 3_600_000
            LocalServerSocket("zenptt-acceptance-$job").use { server ->
                do {
                    val waitMs = if (connections == 0) 30_000 else {
                        check(suspendCase && recoveries == 0)
                        (requireNotNull(reconnectDeadline) - SystemClock.elapsedRealtime()).coerceAtLeast(0).toInt()
                    }
                    val pending = StructPollfd().apply {
                        fd = server.fileDescriptor
                        events = OsConstants.POLLIN.toShort()
                    }
                    check(waitMs > 0 && Os.poll(arrayOf(pending), waitMs) > 0 &&
                        (pending.revents.toInt() and OsConstants.POLLIN) != 0) { "Control connection deadline expired" }
                    server.accept().use { socket ->
                        if (connections++ > 0) recoveries++
                        // The capacity source runs for31 seconds without another control request.
                        socket.soTimeout = if (custodyCase == "capacity-recovery") CAPACITY_CONTROL_IDLE_TIMEOUT_MS else 30_000
                        while (!stopped && SystemClock.elapsedRealtime() < deadline) {
                            val raw = try {
                                readCommand(socket.inputStream)
                            } catch (error: IOException) {
                                // A lost reply is ambiguous and remains fatal. Only an
                                // armed idle reader may retain this exact VM/sequence.
                                if (!suspendCase || recoveries != 0 ||
                                    reconnectDeadline?.let { SystemClock.elapsedRealtime() < it } != true) throw error
                                break
                            }
                            val request = Json.parseToJsonElement(raw).jsonObject
                            check(request["job"]!!.jsonPrimitive.content == job)
                            check(request["sequence"]!!.jsonPrimitive.int == sequence++)
                            val entered = System.nanoTime()
                            val payload = when (request["command"]!!.jsonPrimitive.content) {
                                "playback-hold" -> {
                                    check(custodyCase != null || functional)
                                    when (request["action"]!!.jsonPrimitive.content) {
                                        "arm" -> {
                                            check(audio.snapshot().queuedFrames == 0 && !playbackArmed.getAndSet(true))
                                            audio.setPlaybackStartBarrier {
                                                playbackEntered.set(true)
                                                withTimeout(120_000) { playbackRelease.await() }
                                            }
                                        }
                                        "release" -> playbackRelease.complete(Unit)
                                        "status" -> Unit
                                        else -> error("Unknown playback barrier action")
                                    }
                                    buildJsonObject {
                                        put("entered", playbackEntered.get()); put("released", playbackRelease.isCompleted)
                                    }
                                }
                                "custody-export" -> {
                                    val case = requireNotNull(custodyCase)
                                    capture?.close()
                                    val directory = java.io.File(context.filesDir, "android-acceptance/$job/$case")
                                    check(!directory.exists() && directory.mkdirs()) { "Owned originals already exist" }
                                    val pcmFile = java.io.File(directory, "pcm-s16le48k.bin")
                                    observer.writePcm(pcmFile)
                                    val original = buildJsonObject {
                                        put("job", job); put("case", case); put("build", build)
                                        put("pid", Process.myPid()); put("observation", observer.export(includePcm = false))
                                        put("wire", Json.parseToJsonElement(wire.snapshot().toString()))
                                        put("capture", capture?.let { Json.parseToJsonElement(it.snapshot()) } ?: JsonNull)
                                    }.toString().toByteArray(Charsets.UTF_8)
                                    check(original.size <= 64 * 1024 * 1024)
                                    val observationFile = java.io.File(directory, "observation.json")
                                    check(observationFile.createNewFile())
                                    java.io.FileOutputStream(observationFile).use { output ->
                                        output.write(original); output.fd.sync()
                                    }
                                    buildJsonObject {
                                        put("job", job); put("case", case); put("build", build)
                                        putJsonObject("files") {
                                            for (file in listOf(pcmFile, observationFile)) putJsonObject(file.name) {
                                                put("path", "files/android-acceptance/$job/$case/${file.name}")
                                                put("bytes", file.length()); put("sha256", V5CaptureTrace.packetHash(file.readBytes()))
                                            }
                                        }
                                    }
                                }
                                "public-send-hold" -> {
                                    when (request["action"]!!.jsonPrimitive.content) {
                                        "arm" -> {
                                            check(actual.state.value.status == SessionStatus.Ready)
                                            check(restorePublicListener == null && publicQueueEntered.count == 1L)
                                            val lock = ownField(client, "stateLock")
                                            val field = client.javaClass.getDeclaredField("listener").apply { isAccessible = true }
                                            synchronized(lock) {
                                                val original = field.get(client) as ConnectionListener
                                                val held = object : ConnectionListener by original {
                                                    override fun onAudioQueue(bytes: Long, exceeded: Boolean) {
                                                        original.onAudioQueue(bytes, exceeded)
                                                        if (holdNextPublicQueue.compareAndSet(true, false)) {
                                                            publicQueueEntered.countDown()
                                                            if (!releasePublicQueue.await(if (suspendCase) SUSPEND_CONTROL_TIMEOUT_MS / 1000 else 20, TimeUnit.SECONDS)) {
                                                                publicQueueFailure.set("public_queue_barrier_timeout")
                                                                error("Public queue barrier expired")
                                                            }
                                                        }
                                                    }
                                                }
                                                holdNextPublicQueue.set(true)
                                                field.set(client, held)
                                                restorePublicListener = {
                                                    synchronized(lock) {
                                                        if (field.get(client) === held) field.set(client, original)
                                                    }
                                                }
                                            }
                                        }
                                        "release" -> releasePublicQueue.countDown()
                                        "status" -> Unit
                                        else -> error("Unknown public queue barrier action")
                                    }
                                    buildJsonObject {
                                        put("entered", publicQueueEntered.count == 0L)
                                        put("released", releasePublicQueue.count == 0L)
                                        put("failure", publicQueueFailure.get())
                                    }
                                }
                                "control-suspend" -> {
                                    check(suspendCase && reconnectDeadline == null && recoveries == 0)
                                    reconnectDeadline = SystemClock.elapsedRealtime() + SUSPEND_CONTROL_TIMEOUT_MS
                                    buildJsonObject { put("armed", true); put("pid", Process.myPid()) }
                                }
                                "clock" -> buildJsonObject {
                                    put("nanoTime", entered); put("elapsedNs", SystemClock.elapsedRealtimeNanos())
                                    put("uptimeMs", SystemClock.uptimeMillis()); put("pid", Process.myPid())
                                    put("controlRecoveries", recoveries)
                                }
                                "wire" -> Json.parseToJsonElement(wire.snapshot().toString())
                                "socket-nodelay" -> {
                                    check(profile == "socket-writes")
                                    check(actual.state.value.status == SessionStatus.Ready && audio.snapshot().queuedFrames == 0)
                                    val expected = request["expected"]!!.jsonPrimitive.boolean
                                    val enabled = request["enabled"]!!.jsonPrimitive.boolean
                                    val change = requireNotNull(socketWrites).setTcpNoDelay(expected, enabled)
                                    buildJsonObject {
                                        put("socket", change.socket); put("before", change.before); put("after", change.after)
                                        put("entered_elapsed_ns", change.enteredElapsedNs)
                                        put("returned_elapsed_ns", change.returnedElapsedNs)
                                    }
                                }
                                "cue-timing" -> {
                                    check(observeCues && cueLog.size < 256)
                                    JsonArray(cueLog.map { cue ->
                                        buildJsonObject {
                                            put("phase", cue.phase.name)
                                            put("indicator", cue.indicator?.name)
                                            put("atMs", cue.atMs)
                                            put("detail", cue.detail)
                                        }
                                    })
                                }
                                "capture-status" -> capture?.let { Json.parseToJsonElement(it.snapshot()) } ?: JsonNull
                                "snapshot" -> Json.parseToJsonElement(actual.diagnosticSnapshot())
                                "save-snapshot" -> {
                                    check(saveDiagnosticQueue(context, job, build))
                                    buildJsonObject { put("saved", true) }
                                }
                                "server" -> {
                                    val next = request["address"]!!.jsonPrimitive.content
                                    require(next in TEST_SERVER_ADDRESSES)
                                    check(actual.applySettings(next, "10"))
                                    Json.parseToJsonElement(actual.diagnosticSnapshot())
                                }
                                "enable" -> {
                                    actual.overrideDiagnosticPolicyForTest(request["enabled"]!!.jsonPrimitive.boolean)
                                    Json.parseToJsonElement(actual.diagnosticSnapshot())
                                }
                                "trace" -> {
                                    actual.setDetailedTraceEnabled(request["enabled"]!!.jsonPrimitive.boolean)
                                    withTimeout(5_000) { while (actual.detailedTraceSnapshot().closing) delay(5) }
                                    traceStatus(actual.detailedTraceSnapshot())
                                }
                                "fill" -> {
                                    val count = request["count"]!!.jsonPrimitive.int
                                    require(count in 1..10_000)
                                    repeat(count) { actual.recordDiagnostic("state_changed", mapOf("count" to it)) }
                                    // Voice setup needs completion; only queue assertions need the full export.
                                    if (request["receiptOnly"]?.jsonPrimitive?.boolean == true) {
                                        buildJsonObject { put("count", count); put("bufferBytes", diagnostics.sizeBytes()) }
                                    } else Json.parseToJsonElement(actual.diagnosticSnapshot())
                                }
                                "prepare" -> {
                                    check(actual.state.value.status == SessionStatus.Ready && audio.snapshot().queuedFrames == 0)
                                    if (request["sleepBeforePress"]?.jsonPrimitive?.boolean == true) {
                                        val power = ownField(audio, "powerSaveState") as AudioPowerSaveState
                                        check(power.tryEnterSleep(0, audioBusy = false))
                                    }
                                    observer.reset(); capture?.close(); capture = ProtocolV5CaptureObserver()
                                    if (!functional) wire.reset()
                                    enteredFrames.set(0); captureFailure.set(null)
                                    microphonePcm.clear(); encoderPcm.clear()
                                    val variant = request["variant"]!!.jsonPrimitive.int
                                    require(variant in 0..1)
                                    val stimulus = if (functional && !microphoneInput) {
                                        ByteBuffer.allocate(6 * AudioConstants.PCM_BYTES_PER_FRAME)
                                            .order(ByteOrder.LITTLE_ENDIAN).apply {
                                                for (frequency in intArrayOf(900, 1500, 2100, 2700, 3300, 3900)) {
                                                    repeat(320) { sample ->
                                                        putShort((10000 * sin(2 * PI * frequency * sample / 16000)).roundToInt().toShort())
                                                    }
                                                }
                                            }.array()
                                    } else TestAudioSignal.pcm(16_000, variant)
                                    source.set(stimulus)
                                    releaseTail.set(CountDownLatch(1))
                                    buildJsonObject { put("prepared", true) }
                                }
                                "continuous-input" -> {
                                    check(functional && !audio.snapshot().capturing)
                                    audio.beforeCaptureEncode(null)
                                    buildJsonObject { put("input", "AudioRecord") }
                                }
                                "disconnect-session" -> {
                                    check(functional)
                                    PttForegroundService.disconnect(context)
                                    buildJsonObject {}
                                }
                                "connect-session" -> {
                                    check(functional && actual.state.value.currentChannel == null)
                                    PttForegroundService.connect(context, actual.state.value, false)
                                    buildJsonObject {}
                                }
                                "change-channel" -> {
                                    val next = request.getValue("channel").jsonPrimitive.content
                                    check(functional && next == room.dropLast(1) + "SW")
                                    check(actual.applyChannelCode(next))
                                    buildJsonObject {}
                                }
                                "remove-task" -> {
                                    check(functional && bound)
                                    context.unbindService(binding)
                                    bound = false
                                    var taskId = -1
                                    requireNotNull(activity).onActivity {
                                        taskId = it.taskId
                                        it.finishAndRemoveTask()
                                    }
                                    buildJsonObject { put("task", taskId) }
                                }
                                "press" -> {
                                    V5CaptureTrace.emit("audio_mode_at_press") { mapOf("mode" to observedMode.get()) }
                                    val before = if (functional) null else System.nanoTime()
                                    actual.pttDown()
                                    val after = if (before == null) null else System.nanoTime()
                                    buildJsonObject {
                                        if (before != null) {
                                            put("pttBeforeNs", before)
                                            put("pttAfterNs", after)
                                        }
                                    }
                                }
                                "release" -> {
                                    actual.pttUp(); releaseTail.get().countDown()
                                    buildJsonObject { put("released", true) }
                                }
                                "state" -> buildJsonObject {
                                    put("status", actual.state.value.status.name)
                                    if (functional) {
                                        put("channel", actual.state.value.currentChannel)
                                        put("pendingPtt", actual.state.value.pendingPtt)
                                    }
                                    put("audioMode", observedMode.get())
                                    put("pttError", actual.state.value.pttError)
                                    put("connectionDetail", actual.state.value.connectionDetail)
                                    put("capturing", audio.snapshot().capturing)
                                    put("audioRoute", audio.routeStatus.value.name)
                                    put("participants", actual.state.value.participantCount)
                                    put("sentFrames", enteredFrames.get())
                                    put("captureTailReady", enteredFrames.get() == sourceFrames && releaseTail.get().count == 1L)
                                    put("captureError", captureFailure.get())
                                    put("queuedFrames", audio.snapshot().queuedFrames)
                                    put("bufferBytes", diagnostics.sizeBytes())
                                    put("trackActive", observer.trackActive()); put("observer", observer.sample())
                                    if (functional) put("completedChannelFreeCues", completedChannelFreeCues.get())
                                    if (keepOutputActive) put("outputGuardPlaying",
                                        outputSilence?.playState == AudioTrack.PLAYSTATE_PLAYING)
                                    put("trace", traceStatus(actual.detailedTraceSnapshot()))
                                    if (custodyCase != null) {
                                        val lock = ownField(model, "pttTransitionLock")
                                        synchronized(lock) {
                                            val store = ownField(model, "incomingAudio") as IncomingAudioStore
                                            val cursor = store.listenCursor()
                                            putJsonObject("custody") {
                                                put("heldFrames", store.frameCount()); put("peakFrames", store.maxFrameCount)
                                                put("intakePaused", ownField(model, "intakePaused") as Boolean)
                                                put("cursorBurst", cursor.burstIndex); put("cursorNext", cursor.nextSequence)
                                                actual.state.value.receiveFailure?.let { failure -> putJsonObject("failure") {
                                                    put("phase", failure.phase); put("cause", failure.cause)
                                                    put("incarnation", failure.incarnationId); put("burst", failure.burstId)
                                                    put("first", failure.firstSequence); put("next", failure.nextSequence)
                                                } }
                                            }
                                        }
                                    }
                                }
                                "pcm" -> {
                                    check(custodyCase == null) { "Use owned bulk export for custody originals" }
                                    if (functional) check(!audio.snapshot().capturing) { "Capture must stop before export" }
                                    capture?.close()
                                    val original = observer.export()
                                    val captured = encoderPcm.fold(byteArrayOf()) { all, frame -> all + frame }
                                    val microphone = microphonePcm.fold(byteArrayOf()) { all, frame -> all + frame }
                                    buildJsonObject {
                                        original.forEach { (key, value) -> put(key, value) }
                                        put("wire", Json.parseToJsonElement(wire.snapshot().toString()))
                                        put("capture", capture?.let { Json.parseToJsonElement(it.snapshot()) } ?: JsonNull)
                                        if (functional) {
                                            put("job", job); put("build", build); put("channel", room)
                                            put("sourceMode", if (microphoneInput) "microphone" else "controlled-after-native-read")
                                            put("sourceFrames", sourceFrames)
                                            put("microphoneS16le16k", Base64.encodeToString(microphone, Base64.NO_WRAP))
                                            put("encoderS16le16k", Base64.encodeToString(captured, Base64.NO_WRAP))
                                            put("encoderPcmSha256", V5CaptureTrace.packetHash(captured))
                                            put("referencePackets", JsonArray(TestAudioSignal.encode(captured).map { packet ->
                                                JsonPrimitive(Base64.encodeToString(packet, Base64.NO_WRAP))
                                            }))
                                            put("coordinator", Json.parseToJsonElement(nativeCoordinatorState(model).toString()))
                                        }
                                    }
                                }
                                "stop" -> { stopped = true; buildJsonObject { put("stopping", true) } }
                                else -> error("Unknown bounded acceptance command")
                            }
                            val reply = buildJsonObject {
                                put("job", job); put("sequence", sequence - 1); put("enteredNs", entered)
                                put("leavingNs", System.nanoTime()); put("payload", payload)
                            }.toString().toByteArray(Charsets.UTF_8)
                            check(reply.size <= 8 * 1024 * 1024)
                            if (request["command"]!!.jsonPrimitive.content == "pcm" && reply.size > PCM_PART_BYTES) {
                                // The original is frozen once. An explicit reader request between parts
                                // keeps adbd from coalescing the whole response into a single write.
                                val header = buildJsonObject {
                                    put("job", job); put("sequence", sequence - 1)
                                    put("pcmTransfer", reply.size); put("sha256", V5CaptureTrace.packetHash(reply))
                                }
                                val output = socket.outputStream
                                output.write((header.toString() + "\n").toByteArray(Charsets.UTF_8))
                                output.flush()
                                var offset = 0
                                while (offset < reply.size) {
                                    val part = Json.parseToJsonElement(readCommand(socket.inputStream)).jsonObject
                                    check(part["job"]!!.jsonPrimitive.content == job &&
                                        part["sequence"]!!.jsonPrimitive.int == sequence - 1 &&
                                        part["pcmOffset"]!!.jsonPrimitive.int == offset) { "Invalid PCM transfer position" }
                                    val size = minOf(PCM_PART_BYTES, reply.size - offset)
                                    output.write(reply, offset, size)
                                    output.flush()
                                    offset += size
                                }
                            } else {
                                socket.outputStream.write(reply); socket.outputStream.write(10); socket.outputStream.flush()
                            }
                        }
                    }
                } while (!stopped && SystemClock.elapsedRealtime() < deadline)
                check(stopped) { "Acceptance fixture deadline expired" }
            }
        } catch (error: Throwable) {
            primaryFailure = error
            throw error
        } finally {
            val cleanupFailures = mutableListOf<Throwable>()
            releaseTail.get().countDown()
            releasePublicQueue.countDown()
            playbackRelease.complete(Unit)
            runCatching {
                service?.pttUp()
                if (service != null) {
                    PttForegroundService.disconnect(context)
                    withTimeout(5_000) { service!!.awaitAudioCleanup() }
                }
            }.onFailure(cleanupFailures::add)
            runCatching { restorePublicListener?.invoke() }.onFailure(cleanupFailures::add)
            runCatching { restoreModeListener?.invoke() }.onFailure(cleanupFailures::add)
            runCatching { capture?.close() }.onFailure(cleanupFailures::add)
            runCatching { pipeline?.beforeCaptureEncode(null); pipeline?.observePlayback(null); pipeline?.observeLifecycle(null); pipeline?.observeDiagnostics(null); pipeline?.observeCues(null); pipeline?.setPlaybackStartBarrier(null) }.onFailure(cleanupFailures::add)
            runCatching { if (bound) context.unbindService(binding) }.onFailure(cleanupFailures::add)
            runCatching { activity?.close() }.onFailure(cleanupFailures::add)
            runCatching { context.stopService(Intent(context, PttForegroundService::class.java)) }.onFailure(cleanupFailures::add)
            runCatching { outputSilence?.release() }.onFailure(cleanupFailures::add)
            runCatching {
                service?.let { actual ->
                    withTimeout(5_000) {
                        while (actual.detailedTraceSnapshot().enabled || actual.detailedTraceSnapshot().closing) delay(5)
                    }
                }
            }.onFailure(cleanupFailures::add)
            if (primaryFailure != null) cleanupFailures.forEach(primaryFailure::addSuppressed)
            else if (cleanupFailures.isNotEmpty()) {
                cleanupFailures.drop(1).forEach(cleanupFailures.first()::addSuppressed)
                throw cleanupFailures.first()
            }
        }
    }

    private fun silenceTrack(): AudioTrack {
        val silence = ShortArray(48_000 * AudioConstants.FRAME_DURATION_MS / 1_000)
        val track = AudioTrack.Builder()
            .setAudioAttributes(AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build())
            .setAudioFormat(AudioFormat.Builder().setSampleRate(48_000)
                .setEncoding(AudioFormat.ENCODING_PCM_16BIT).setChannelMask(AudioFormat.CHANNEL_OUT_MONO).build())
            .setBufferSizeInBytes(silence.size * Short.SIZE_BYTES)
            .setTransferMode(AudioTrack.MODE_STATIC).build()
        try {
            check(track.write(silence, 0, silence.size) == silence.size)
            check(track.setLoopPoints(0, silence.size, -1) == AudioTrack.SUCCESS)
            track.play()
            return track
        } catch (error: Throwable) {
            track.release()
            throw error
        }
    }

    private fun ownField(owner: Any, name: String): Any = owner.javaClass.getDeclaredField(name).run {
        isAccessible = true; requireNotNull(get(owner))
    }
    private fun readCommand(input: InputStream): String {
        val raw = ByteArrayOutputStream()
        while (raw.size() < 1024) {
            val next = input.read()
            if (next < 0) throw EOFException("Controller closed without stop")
            if (next == 10) return raw.toString(Charsets.UTF_8.name())
            raw.write(next)
        }
        error("Acceptance command exceeds1024 bytes")
    }
    private fun traceStatus(status: TraceStatus) = buildJsonObject {
        put("enabled", status.enabled); put("closing", status.closing); put("segment", status.segment)
        put("failure", status.failure); put("lost", status.lost); put("rejected", status.rejected); put("closed", status.closed)
    }
}
