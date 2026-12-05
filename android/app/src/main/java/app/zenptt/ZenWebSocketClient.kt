// Owns the v5 WebSocket, join/resume handshake, liveness probes, output limits, and reconnect schedule.
// Fences stale socket callbacks and exposes validated events to the session coordinator.
package app.zenptt

import android.os.SystemClock
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import java.net.InetAddress
import java.net.Socket
import java.net.SocketException
import java.util.IdentityHashMap
import java.util.concurrent.atomic.AtomicBoolean
import javax.net.SocketFactory
import kotlin.random.Random

interface ConnectionListener {
    // The coordinator checks transport identity inside its own transition lock.
    fun onCurrentConnection(isCurrent: () -> Boolean, callback: () -> Unit) {
        if (isCurrent()) callback()
    }
    fun onControl(event: ControlEvent)
    fun onAudio(message: ByteArray)
    fun onReconnecting(attempt: Int)
    fun onConnectionError()
    fun onTerminalClose(code: Int) = onConnectionError()
    fun onConnectionDiagnostic(detail: String) = Unit
    // Called under the transport lock. Implementations must only enqueue diagnostics.
    fun onConnectionTrace(event: String, values: Map<String, Any>) = Unit
    fun onConnectionDisconnected(detail: String) = Unit
    fun onAudioQueue(queueBytes: Long, limitExceeded: Boolean) = Unit
}

interface NetworkMonitor {
    fun start(onAvailable: () -> Unit)
    fun stop()
}

object NoOpNetworkMonitor : NetworkMonitor {
    override fun start(onAvailable: () -> Unit) = Unit
    override fun stop() = Unit
}

interface ConnectionClient {
    fun connect(address: String, channel: String, listener: ConnectionListener)
    fun requestPtt(requestId: String): Boolean = false
    fun releasePtt(requestId: String): Boolean = false
    fun cancelPtt(requestId: String): Boolean = releasePtt(requestId)
    fun finishBurst(burstId: String, finalNextSequence: Long): Boolean = false
    fun listen(burstIndex: Long, nextSequence: Long): Boolean = false
    fun sendAudio(message: ByteArray): Boolean
    fun sendAudio(message: ByteArray, maySend: () -> Boolean): Boolean = maySend() && sendAudio(message)
    fun skipAudio(burstId: String, nextSequence: Long): Boolean = false
    fun pauseIntake() = Unit
    fun resumeIntake() = Unit
    fun disconnect()
}

data class ReconnectAttempt(val number: Int, val delayMs: Long)

class ReconnectPolicy(
    private val delaysMs: LongArray = ZenWebSocketClient.RECONNECT_DELAYS_MS,
    private val steadyDelayMs: Long = ZenWebSocketClient.STEADY_RECONNECT_DELAY_MS,
) {
    private var index = 0

    fun next(): ReconnectAttempt {
        val number = if (index == Int.MAX_VALUE) Int.MAX_VALUE else index + 1
        val delayMs = delaysMs.getOrNull(index) ?: steadyDelayMs
        val attempt = ReconnectAttempt(number, delayMs)
        index = number
        return attempt
    }

    fun reset() {
        index = 0
    }
}

private data class ResumeContext(val token: String, val generation: Int)

internal fun webSocketHttpClient(
    httpClient: OkHttpClient,
    socketFactory: SocketFactory = httpClient.socketFactory,
): OkHttpClient = httpClient.newBuilder()
    .pingInterval(0, java.util.concurrent.TimeUnit.MILLISECONDS)
    .socketFactory(object : SocketFactory() {
        override fun createSocket(): Socket = socketFactory.createSocket().withTcpNoDelay()
        override fun createSocket(host: String?, port: Int): Socket =
            socketFactory.createSocket(host, port).withTcpNoDelay()
        override fun createSocket(host: String?, port: Int, localHost: InetAddress?, localPort: Int): Socket =
            socketFactory.createSocket(host, port, localHost, localPort).withTcpNoDelay()
        override fun createSocket(host: InetAddress?, port: Int): Socket =
            socketFactory.createSocket(host, port).withTcpNoDelay()
        override fun createSocket(host: InetAddress?, port: Int, localHost: InetAddress?, localPort: Int): Socket =
            socketFactory.createSocket(host, port, localHost, localPort).withTcpNoDelay()
    }).build()

private fun Socket.withTcpNoDelay(): Socket {
    // Interactive voice must not wait behind an unacknowledged small control frame.
    try {
        tcpNoDelay = true
        if (!tcpNoDelay) throw SocketException("WebSocket TCP_NODELAY was not enabled")
        return this
    } catch (failure: Throwable) {
        try { close() } catch (closeFailure: Throwable) {
            if (closeFailure !== failure) failure.addSuppressed(closeFailure)
        }
        throw failure
    }
}

class ZenWebSocketClient(
    private val httpClient: OkHttpClient = OkHttpClient(),
    private val scope: CoroutineScope = CoroutineScope(SupervisorJob() + Dispatchers.IO),
    private val wait: suspend (Long) -> Unit = { delay(it) },
    private val reconnectPolicy: ReconnectPolicy = ReconnectPolicy(),
    private val reconnectJitterMs: () -> Long = { Random.nextLong(0, 101) },
    private val elapsedRealtimeMs: () -> Long = SystemClock::elapsedRealtime,
    private val audioQueueLimitBytes: Long = MAX_INTERNAL_QUEUE_BYTES,
    private val networkMonitor: NetworkMonitor = NoOpNetworkMonitor,
    private val webSocketFactory: (Request, WebSocketListener) -> WebSocket = webSocketHttpClient(httpClient)::newWebSocket,
) : ConnectionClient {
    private val stateLock = Any()
    private val sendLock = stateLock
    @Volatile private var socket: WebSocket? = null
    @Volatile private var readySocket: WebSocket? = null
    private var listener: ConnectionListener? = null
    private var address = ""
    private var channel = ""
    private var reconnectJob: Job? = null
    private var pingJob: Job? = null
    private var readinessJob: Job? = null
    private var openingGeneration: Long? = null
    @Volatile private var intentionalClose = false
    @Volatile private var generation = 0L
    private var resumeContext: ResumeContext? = null
    private var lastResumeGeneration = 0
    private val audioBacklogReported = AtomicBoolean(false)
    private var heartbeat = HeartbeatState()
    private var wireGeneration = 1
    private var policy = AudioPolicy.Default
    private var retainedSnapshot: SessionSnapshot? = null
    private var intakePaused = false
    private var activeListen: ListenCursor? = null
    private var pendingRequestId: String? = null
    private val gracefulCloseJobs = IdentityHashMap<WebSocket, Job?>()

    override fun connect(address: String, channel: String, listener: ConnectionListener) {
        val targetChannel = InputValidator.channelCode(channel) ?: channel
        val previousSocket = synchronized(stateLock) {
            val sameLogicalTarget = this.address == address && this.channel == targetChannel
            intentionalClose = true
            generation += 1
            reconnectJob?.cancel()
            pingJob?.cancel()
            readinessJob?.cancel()
            val previous = socket
            socket = null
            readySocket = null
            openingGeneration = null
            if (!sameLogicalTarget) {
                resumeContext = null
                lastResumeGeneration = 0
                retainedSnapshot = null
                policy = AudioPolicy.Default
            }
            this.address = address
            this.channel = targetChannel
            this.listener = listener
            reconnectPolicy.reset()
            heartbeat = HeartbeatState()
            intentionalClose = false
            intakePaused = false
            activeListen = null
            pendingRequestId = null
            previous
        }
        previousSocket?.cancel()
        networkMonitor.start(::networkAvailable)
        openSocket()
    }

    override fun requestPtt(requestId: String): Boolean = synchronized(stateLock) {
        if (readySocket == null) return@synchronized false
        val sample = heartbeat.latestSample
        if (sample == null) { pendingRequestId = requestId; true }
        else sendControl(ControlProtocol.pttRequest(requestId, sample.id, sample.c4), TraceControl.PttRequest)
    }

    override fun cancelPtt(requestId: String): Boolean = synchronized(stateLock) {
        if (pendingRequestId == requestId) pendingRequestId = null
        sendControl(ControlProtocol.pttCancel(requestId), TraceControl.PttCancel)
    }

    override fun skipAudio(burstId: String, nextSequence: Long): Boolean =
        sendControl(ControlProtocol.uplinkSkip(burstId, nextSequence), TraceControl.UplinkSkip)

    override fun pauseIntake() {
        val current = synchronized(stateLock) {
            intakePaused = true
            reconnectJob?.cancel(); reconnectJob = null
            socket?.let { generation to it }
        } ?: return
        terminateSocket(current.first, current.second, "queue_full")
        current.second.close(1001, "receiver_capacity")
        scope.launch { wait(GRACEFUL_DISCONNECT_TIMEOUT_MS); current.second.cancel() }
    }

    override fun resumeIntake() {
        val current = synchronized(stateLock) {
            if (!intakePaused) return
            intakePaused = false
            generation
        }
        scheduleReconnect(current, immediate = true)
    }

    override fun releasePtt(requestId: String): Boolean = cancelPtt(requestId)

    override fun finishBurst(burstId: String, finalNextSequence: Long): Boolean =
        sendControl(ControlProtocol.burstEnd(burstId, finalNextSequence), TraceControl.BurstEnd)

    override fun listen(burstIndex: Long, nextSequence: Long): Boolean {
        val cursor = ListenCursor(burstIndex, nextSequence)
        val replacement = synchronized(stateLock) {
            val current = readySocket ?: return false
            if (activeListen == cursor) return true
            if (activeListen == null) {
                activeListen = cursor
                val sent = sendTextBounded(current, ControlProtocol.listen(burstIndex, nextSequence), TraceControl.Listen)
                if (!sent && activeListen == cursor) activeListen = null
                DetailedTrace.emit(TraceEvent.Listen) { TraceFacts(first = burstIndex, next = nextSequence, accepted = sent) }
                return sent
            }
            generation to current
        }
        // Replacing a continuing subscription must fence already buffered old callbacks.
        expireSocket(replacement.first, replacement.second, null, "Listen cursor requires a new transport")
        return false
    }

    override fun sendAudio(message: ByteArray): Boolean = sendAudio(message) { true }

    override fun sendAudio(message: ByteArray, maySend: () -> Boolean): Boolean {
        val webSocket = readySocket ?: return false
        val sent = sendBytesBounded(webSocket, message, maySend)
        if (!sent) currentListener()?.onConnectionDiagnostic("Audio WebSocket queue rejected a frame")
        return sent
    }

    private fun sendControl(message: String, kind: TraceControl): Boolean {
        val webSocket = readySocket ?: return false
        return sendTextBounded(webSocket, message, kind)
    }

    internal fun sendPing(id: Int, sentAtMs: Long): Boolean {
        val webSocket = readySocket ?: return false
        return sendPing(webSocket, id, sentAtMs)
    }

    internal fun pendingPingCount(): Int = synchronized(stateLock) { heartbeat.pendingCount }

    private fun sendPing(webSocket: WebSocket, id: Int, sentAtMs: Long): Boolean {
        val sent = sendTextBounded(webSocket, ControlProtocol.ping(id, sentAtMs), TraceControl.Ping)
        DetailedTrace.emit(TraceEvent.Heartbeat) { TraceFacts(operation = id.toLong(), time = sentAtMs, accepted = sent, reason = TraceReason.Requested) }
        return sent
    }

    private fun sendBytesBounded(webSocket: WebSocket, message: ByteArray, maySend: () -> Boolean): Boolean {
        val bytes = ByteString.of(*message)
        reportAudioQueue(webSocket, message.size.toLong())
        val sent = synchronized(stateLock) {
            if (socket !== webSocket || readySocket !== webSocket || intentionalClose) return@synchronized false
            val attemptGeneration = generation
            val fits = fitsQueue(webSocket, message.size.toLong())
            val publicAt = elapsedRealtimeMs()
            val admitted = fits && maySend() && socket === webSocket && readySocket === webSocket && !intentionalClose
            val accepted = admitted && webSocket.send(bytes)
            DetailedTrace.emit(TraceEvent.PublicSend) { TraceFacts(generation = attemptGeneration,
                bytes = message.size.toLong(), time = publicAt, accepted = accepted,
                returned = elapsedRealtimeMs(),
                reason = if (!fits) TraceReason.Capacity else if (!admitted) TraceReason.Refused else if (accepted) TraceReason.Accepted else TraceReason.Failed) }
            accepted
        }
        reportAudioQueue(webSocket)
        return sent
    }

    private fun sendTextBounded(webSocket: WebSocket, message: String, kind: TraceControl): Boolean = synchronized(stateLock) {
        fun current(): Boolean = socket === webSocket ||
            (kind == TraceControl.Disconnect && gracefulCloseJobs.containsKey(webSocket))
        if (!current()) return@synchronized false
        val encodedSize = message.toByteArray(Charsets.UTF_8).size.toLong()
        (fitsQueue(webSocket, encodedSize) && current() && webSocket.send(message)).also { accepted ->
            DetailedTrace.emit(TraceEvent.PublicSend) { TraceFacts(generation = generation, bytes = encodedSize, accepted = accepted, control = kind, inbound = false) }
        }
    }

    private fun fitsQueue(webSocket: WebSocket, encodedSize: Long): Boolean {
        val queuedSize = webSocket.queueSize()
        return encodedSize <= audioQueueLimitBytes &&
            queuedSize <= audioQueueLimitBytes - encodedSize
    }

    private fun reportAudioQueue(webSocket: WebSocket, offeredBytes: Long = 0) {
        val target = currentListener() ?: return
        target.onCurrentConnection({ socket === webSocket && !intentionalClose }) {
            val queueBytes = webSocket.queueSize()
            val exceeded = offeredBytes > audioQueueLimitBytes || queueBytes >= audioQueueLimitBytes - offeredBytes
            target.onAudioQueue(queueBytes, exceeded)
            if (exceeded && audioBacklogReported.compareAndSet(false, true)) {
                target.onConnectionDiagnostic("Audio backlog exceeded: ${queueBytes}B")
            } else if (queueBytes < audioQueueLimitBytes / 2) audioBacklogReported.set(false)
        }
    }

    private fun deliverGeneration(target: ConnectionListener?, expected: Long, action: (ConnectionListener) -> Unit) {
        target?.onCurrentConnection({ !intentionalClose && generation == expected }) { action(target) }
    }

    private fun currentListener(): ConnectionListener? = synchronized(stateLock) { listener }

    override fun disconnect() {
        val closingSocket = synchronized(stateLock) {
            intentionalClose = true
            generation += 1
            reconnectJob?.cancel()
            pingJob?.cancel()
            readinessJob?.cancel()
            val current = socket
            if (current != null) gracefulCloseJobs[current] = null
            socket = null
            readySocket = null
            openingGeneration = null
            listener = null
            policy = AudioPolicy.Default
            activeListen = null
            resumeContext = null
            lastResumeGeneration = 0
            heartbeat = HeartbeatState()
            current
        }
        networkMonitor.stop()
        closingSocket?.let { webSocket ->
            val timeoutJob = scope.launch(start = CoroutineStart.LAZY) {
                wait(GRACEFUL_DISCONNECT_TIMEOUT_MS)
                val stillClosing = synchronized(stateLock) {
                    if (!gracefulCloseJobs.containsKey(webSocket)) false else {
                        gracefulCloseJobs.remove(webSocket)
                        true
                    }
                }
                if (stillClosing) webSocket.cancel()
            }
            val tracked = synchronized(stateLock) {
                if (!gracefulCloseJobs.containsKey(webSocket)) false else {
                    gracefulCloseJobs[webSocket] = timeoutJob
                    true
                }
            }
            if (tracked) timeoutJob.start() else timeoutJob.cancel()
            sendTextBounded(webSocket, ControlProtocol.disconnect(), TraceControl.Disconnect)
            synchronized(sendLock) {
                webSocket.close(1000, "client_disconnect")
            }
        }
    }

    private fun openSocket() {
        val socketState = synchronized(stateLock) {
            if (intentionalClose || intakePaused) return
            generation += 1
            openingGeneration = generation
            val resume = resumeContext?.let {
                check(lastResumeGeneration < Int.MAX_VALUE)
                ResumeContext(it.token, ++lastResumeGeneration)
            }
            wireGeneration = resume?.generation ?: 1
            SocketAttempt(generation, address, channel, resume)
        }
        val (socketGeneration, socketAddress, socketChannel, reservedResume) = socketState
        DetailedTrace.emit(TraceEvent.Transport) { TraceFacts(generation = socketGeneration, reason = TraceReason.Start) }
        val request = Request.Builder()
            .url(socketAddress.trimEnd('/') + "/ws")
            .header("Sec-WebSocket-Protocol", WEBSOCKET_SUBPROTOCOL)
            .build()
        val newSocket = try {
            webSocketFactory(request, SocketListener(socketGeneration, socketChannel, reservedResume))
        } catch (error: Exception) {
            synchronized(stateLock) {
                if (openingGeneration == socketGeneration) {
                    openingGeneration = null
                    connectionTrace("transport", "throw", reason = if (error is java.net.SocketTimeoutException)
                        "open_timeout" else "websocket_error")
                }
            }
            scheduleReconnect(socketGeneration)
            return
        }
        val accepted = synchronized(stateLock) {
            when {
                intentionalClose || generation != socketGeneration -> false
                socket === newSocket -> true
                socket == null && openingGeneration == socketGeneration -> {
                    socket = newSocket
                    readySocket = null
                    openingGeneration = null
                    true
                }
                else -> false
            }
        }
        if (!accepted) newSocket.cancel()
    }

    private fun scheduleReconnect(failedGeneration: Long, immediate: Boolean = true) {
        synchronized(stateLock) {
            if (intentionalClose || intakePaused || generation != failedGeneration || reconnectJob?.isActive == true) return
            reconnectJob = scope.launch {
                val attempt = synchronized(stateLock) { reconnectPolicy.next() }
                val reconnectListener = synchronized(stateLock) {
                    if (!intentionalClose && generation == failedGeneration) listener else null
                } ?: return@launch
                deliverGeneration(reconnectListener, failedGeneration) { it.onReconnecting(attempt.number) }
                if (!immediate || attempt.number > 1) wait(attempt.delayMs + reconnectJitterMs())
                val retry = synchronized(stateLock) {
                    val current = !intentionalClose && generation == failedGeneration
                    reconnectJob = null
                    current
                }
                if (retry) openSocket()
            }
        }
    }

    private fun networkAvailable() {
        val failedGeneration = synchronized(stateLock) {
            if (intentionalClose || socket != null || openingGeneration != null) return
            reconnectJob?.cancel()
            reconnectJob = null
            generation
        }
        scheduleReconnect(failedGeneration, immediate = true)
    }

    private data class SocketAttempt(val generation: Long, val address: String, val channel: String, val resume: ResumeContext?)

    private fun heartbeatTick(socketGeneration: Long, webSocket: WebSocket): Boolean {
        val failure = synchronized(stateLock) {
            if (intentionalClose || generation != socketGeneration || socket !== webSocket) return false
            try {
                val now = elapsedRealtimeMs()
                if (heartbeat.expired(now, policy)) "pong_timeout"
                else {
                    val ping = heartbeat.nextPing(now, policy)
                    if (ping != null && !sendPing(webSocket, ping.first, ping.second)) "send_failed"
                    else null
                }
            } catch (_: IllegalArgumentException) { "clock" }
        }
        if (failure != null) expireSocket(socketGeneration, webSocket, failure,
            when (failure) {
                "pong_timeout" -> "Application pong deadline expired"
                "send_failed" -> "Application ping send failed"
                else -> "Invalid elapsed clock"
            })
        return failure == null
    }

    private fun startPing(socketGeneration: Long, webSocket: WebSocket) {
        synchronized(stateLock) {
            if (generation != socketGeneration || socket !== webSocket) return
            pingJob?.cancel()
            heartbeat = HeartbeatState()
        }
        if (!heartbeatTick(socketGeneration, webSocket)) return
        schedulePingCheck(socketGeneration, webSocket)
    }

    private fun schedulePingCheck(socketGeneration: Long, webSocket: WebSocket) {
        synchronized(stateLock) {
            if (generation != socketGeneration || socket !== webSocket) return
            pingJob?.cancel()
            pingJob = scope.launch {
                while (true) {
                    val remaining = runCatching {
                        synchronized(stateLock) {
                            if (generation != socketGeneration || socket !== webSocket) return@launch
                            heartbeat.delayUntilCheck(elapsedRealtimeMs(), policy)
                        }
                    }.getOrElse {
                        expireSocket(socketGeneration, webSocket, "clock", "Invalid elapsed clock")
                        return@launch
                    }
                    wait(remaining)
                    if (!heartbeatTick(socketGeneration, webSocket)) return@launch
                }
            }
        }
    }

    private inner class SocketListener(
        private val socketGeneration: Long,
        private val socketChannel: String,
        private val reservedResume: ResumeContext?,
    ) : WebSocketListener() {
        private val joinKind = when {
            reservedResume != null -> "resume"
            socketChannel == ECHO_CHANNEL -> "join_echo"
            else -> "join"
        }
        private var opened = false
        private var sessionRequestSent = false

        override fun onOpen(webSocket: WebSocket, response: Response) {
            if (!activateCurrentSocket(webSocket)) { webSocket.cancel(); return }
            if (response.header("Sec-WebSocket-Protocol") != WEBSOCKET_SUBPROTOCOL) {
                expireSocket(socketGeneration, webSocket, "protocol", "Protocol v5 was not negotiated")
                return
            }
            synchronized(stateLock) {
                if (!isCurrentSocket(webSocket)) return
                opened = true
                readinessJob?.cancel()
                readinessJob = scope.launch {
                    wait(READINESS_TIMEOUT_MS)
                    expireSocket(socketGeneration, webSocket, "snapshot_timeout", "Snapshot readiness watchdog expired")
                }
            }
            startPing(socketGeneration, webSocket)
            val sent = synchronized(stateLock) {
                if (!isCurrentSocket(webSocket)) return
                connectionTrace("send", "select", kind = joinKind)
                val accepted = when {
                    reservedResume != null -> sendTextBounded(webSocket,
                        ControlProtocol.resume(reservedResume.token, reservedResume.generation), TraceControl.Resume)
                    socketChannel == ECHO_CHANNEL -> sendTextBounded(webSocket, ControlProtocol.joinEcho(), TraceControl.Join)
                    else -> sendTextBounded(webSocket, ControlProtocol.join(socketChannel), TraceControl.Join)
                }
                sessionRequestSent = accepted
                accepted
            }
            if (!sent) expireSocket(socketGeneration, webSocket, "send_failed", "Session request send failed")
        }

        override fun onMessage(webSocket: WebSocket, text: String) {
            if (!isCurrentSocket(webSocket)) {
                DetailedTrace.emit(TraceEvent.Validation) { TraceFacts(generation = socketGeneration, reason = TraceReason.Stale) }
                return
            }
            val event = try {
                ControlProtocol.parse(text)
            } catch (error: Exception) {
                DetailedTrace.emit(TraceEvent.Validation) { TraceFacts(generation = socketGeneration, bytes = text.length.toLong(), accepted = false, reason = TraceReason.Invalid) }
                currentListener()?.onConnectionDiagnostic("Invalid server message: ${error.javaClass.simpleName}")
                currentListener()?.onConnectionError()
                expireSocket(socketGeneration, webSocket, "protocol", "Invalid server message")
                return
            }
            if (!recordInboundActivity(webSocket)) return
            DetailedTrace.emit(TraceEvent.Validation) { TraceFacts(generation = socketGeneration, bytes = text.length.toLong(), accepted = true, control = event.traceControl(), inbound = true) }
            when (event) {
                is ControlEvent.Snapshot -> {
                    if (!joined(webSocket, event.session)) {
                        expireSocket(socketGeneration, webSocket, "invalid_snapshot", "Snapshot does not match the reserved session")
                        return
                    }
                }
                is ControlEvent.Pong -> {
                    val result = try {
                        synchronized(stateLock) {
                            if (!isCurrentSocket(webSocket)) return
                            heartbeat.pong(event, elapsedRealtimeMs(), policy).also {
                                if (it == PongResult.InvalidSample) {
                                    connectionTrace("clock", "refuse", kind = "pong", facts = mapOf("operation" to event.id))
                                }
                            }
                        }
                    } catch (_: IllegalArgumentException) {
                        expireSocket(socketGeneration, webSocket, "clock", "Invalid elapsed clock")
                        return
                    }
                    DetailedTrace.emit(TraceEvent.Heartbeat) { TraceFacts(generation = socketGeneration, operation = event.id.toLong(), time = event.clientSendMs, accepted = result == PongResult.Valid) }
                    if (result == PongResult.Unmatched) return
                    if (result == PongResult.Late) {
                        expireSocket(socketGeneration, webSocket, "pong_timeout", "Application pong deadline expired")
                        return
                    }
                    if (result == PongResult.Valid) synchronized(stateLock) {
                        if (!isCurrentSocket(webSocket)) return
                        pendingRequestId?.let {
                            pendingRequestId = null
                            requestPtt(it)
                        }
                    }
                    if (heartbeatTick(socketGeneration, webSocket)) schedulePingCheck(socketGeneration, webSocket)
                }
                is ControlEvent.ListenReset -> synchronized(stateLock) {
                    if (isCurrentSocket(webSocket)) activeListen = null
                }
                is ControlEvent.ResumeRejected -> {
                    val termination = synchronized(stateLock) {
                        if (!isCurrentSocket(webSocket)) return
                        if (!sessionRequestSent || reservedResume == null || readySocket != null) {
                            null
                        } else {
                            connectionTrace("transport", "receive", reason = event.reason, kind = "resume_rejected")
                            resumeContext = null
                            lastResumeGeneration = 0
                            retainedSnapshot = null
                            policy = AudioPolicy.Default
                            terminateSocket(socketGeneration, webSocket, null)
                        }
                    }
                    if (termination == null) {
                        expireSocket(socketGeneration, webSocket, "protocol", "Unexpected resume rejection")
                    } else {
                        deliverGeneration(termination.listener, socketGeneration) { it.onControl(event) }
                        webSocket.cancel()
                        scheduleReconnect(socketGeneration)
                    }
                    return
                }
                is ControlEvent.Error -> if (event.code == "not_joined") {
                    expireSocket(socketGeneration, webSocket, "not_joined", "The server no longer recognizes this connection")
                    return
                }
                else -> Unit
            }
            deliver(webSocket) { it.onControl(event) }
        }

        private fun deliver(webSocket: WebSocket, action: (ConnectionListener) -> Unit) {
            val target = currentListener() ?: return
            target.onCurrentConnection({ recordInboundActivity(webSocket) }) { action(target) }
        }

        private fun joined(webSocket: WebSocket, session: SessionSnapshot): Boolean = synchronized(stateLock) {
            if (!isCurrentSocket(webSocket) || !sessionRequestSent || readySocket != null) return@synchronized false
            val previous = retainedSnapshot
            if (session.channel != socketChannel) return@synchronized false
            if (session.generation != (reservedResume?.generation ?: 1)) return@synchronized false
            if (reservedResume == null && session.floor?.owned == true) return@synchronized false
            if (reservedResume != null && (previous == null || session.resumeToken != reservedResume.token ||
                session.memberId != previous.memberId || session.channelIncarnationId != previous.channelIncarnationId ||
                session.audioPolicy != previous.audioPolicy || session.lastRequestSeq < previous.lastRequestSeq)) return@synchronized false
            readinessJob?.cancel(); readinessJob = null
            resumeContext = ResumeContext(session.resumeToken, session.generation)
            lastResumeGeneration = maxOf(lastResumeGeneration, session.generation)
            retainedSnapshot = session
            policy = session.audioPolicy
            readySocket = socket
            reconnectPolicy.reset()
            audioBacklogReported.set(false)
            connectionTrace("transport", "complete", kind = joinKind)
            true
        }

        override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
            if (!recordInboundActivity(webSocket)) return
            deliver(webSocket) { it.onAudio(bytes.toByteArray()) }
        }

        override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
            // OkHttp completes a peer-initiated close only after our reply.
            // An empty close is reported as 1005, which cannot be sent on the wire.
            if (code in TERMINAL_CLOSE_CODES) handleClosed(webSocket, code, reason)
            webSocket.close(if (code == 1005) 1001 else code, null)
        }

        override fun onClosed(webSocket: WebSocket, code: Int, reason: String) = handleClosed(webSocket, code, reason)

        private fun handleClosed(webSocket: WebSocket, code: Int, reason: String) {
            val termination = terminateSocket(socketGeneration, webSocket, "websocket_close", code) ?: return
            DetailedTrace.emit(TraceEvent.Transport) { TraceFacts(generation = socketGeneration, count = code.toLong(), reason = TraceReason.Stop) }
            if (code in TERMINAL_CLOSE_CODES) {
                termination.listener?.let { target ->
                    target.onCurrentConnection({ generation == socketGeneration }) { target.onTerminalClose(code) }
                }
            } else {
                deliverGeneration(termination.listener, socketGeneration) {
                    it.onConnectionDisconnected("WebSocket closed: code=$code reason=${reason.take(120)}")
                }
                scheduleReconnect(socketGeneration)
            }
        }

        override fun onFailure(webSocket: WebSocket, throwable: Throwable, response: Response?) {
            val termination = synchronized(stateLock) {
                terminateSocket(socketGeneration, webSocket,
                    if (!opened && throwable is java.net.SocketTimeoutException) "open_timeout" else "websocket_error")
            } ?: return
            val responseCode = response?.code?.let { " HTTP $it" }.orEmpty()
            val message = throwable.message?.lineSequence()?.firstOrNull()?.take(160) ?: "no message"
            deliverGeneration(termination.listener, socketGeneration) {
                it.onConnectionDisconnected("${throwable.javaClass.simpleName}: $message$responseCode")
            }
            scheduleReconnect(socketGeneration)
        }

        private fun currentListener(): ConnectionListener? = synchronized(stateLock) {
            if (isCurrent()) listener else null
        }

        private fun isCurrentSocket(webSocket: WebSocket): Boolean =
            synchronized(stateLock) { isCurrent() && socket === webSocket }

        private fun recordInboundActivity(webSocket: WebSocket): Boolean =
            synchronized(stateLock) { isCurrent() && socket === webSocket && !intakePaused }

        private fun activateCurrentSocket(webSocket: WebSocket): Boolean = synchronized(stateLock) {
            if (!isCurrent()) false else when {
                socket === webSocket -> true
                socket == null && openingGeneration == socketGeneration -> {
                    socket = webSocket
                    readySocket = null
                    openingGeneration = null
                    true
                }
                else -> false
            }
        }

        private fun isCurrent(): Boolean = !intentionalClose && generation == socketGeneration
    }

    private data class SocketTermination(val listener: ConnectionListener?)

    private fun connectionTrace(
        event: String, action: String, reason: String? = null, kind: String? = null,
        facts: Map<String, Any> = emptyMap(),
    ) {
        listener?.onConnectionTrace(event, buildMap {
            put("action", action); put("generation", wireGeneration)
            reason?.let { put("reason", it) }
            kind?.let { put("kind", it) }
            putAll(facts)
        })
    }

    private fun terminateSocket(socketGeneration: Long, webSocket: WebSocket, reason: String?, code: Int? = null): SocketTermination? {
        var gracefulJob: Job? = null
        val termination = synchronized(stateLock) {
            if (gracefulCloseJobs.containsKey(webSocket)) {
                gracefulJob = gracefulCloseJobs.remove(webSocket)
                null
            } else if (intentionalClose || generation != socketGeneration ||
                (reason == "snapshot_timeout" && readySocket === webSocket)) {
                null
            } else if (
                socket !== webSocket &&
                !(socket == null && openingGeneration == socketGeneration)
            ) {
                null
            } else {
                if (code in TERMINAL_CLOSE_CODES) {
                    intentionalClose = true
                    resumeContext = null
                    lastResumeGeneration = 0
                    retainedSnapshot = null
                    policy = AudioPolicy.Default
                }
                val timeout = heartbeat.timeout.takeUnless { code in TERMINAL_CLOSE_CODES }
                if (timeout != null || reason != null) {
                    connectionTrace("transport", if (code != null && timeout == null) "close" else "retry",
                        reason = if (timeout != null) "pong_timeout" else reason,
                        kind = "late_pong".takeIf { timeout?.late == true }, facts = buildMap {
                            if (timeout == null) code?.let { put("code", it) }
                            timeout?.let {
                                put("operation", it.id); put("pingSent", it.sent); put("waitMs", it.waitMs)
                            }
                            heartbeat.latestSample?.let { put("timestamp", it.c4); put("rtt", it.rtt) }
                        })
                }
                pingJob?.cancel()
                readinessJob?.cancel()
                readinessJob = null
                heartbeat = HeartbeatState()
                activeListen = null
                socket = null
                readySocket = null
                if (openingGeneration == socketGeneration) openingGeneration = null
                SocketTermination(listener)
            }
        }
        gracefulJob?.cancel()
        return termination
    }

    private fun expireSocket(socketGeneration: Long, webSocket: WebSocket, reason: String?, detail: String) {
        val termination = terminateSocket(socketGeneration, webSocket, reason) ?: return
        deliverGeneration(termination.listener, socketGeneration) {
            it.onConnectionDiagnostic(detail)
            it.onConnectionDisconnected(detail)
        }
        webSocket.cancel()
        scheduleReconnect(socketGeneration)
    }

    companion object {
        const val WEBSOCKET_SUBPROTOCOL = "zenptt.v5"
        const val MAX_INTERNAL_QUEUE_BYTES = 8L * 1024
        const val READINESS_TIMEOUT_MS = 5_000L
        const val GRACEFUL_DISCONNECT_TIMEOUT_MS = 1_000L
        const val STEADY_RECONNECT_DELAY_MS = 5_000L
        private val TERMINAL_CLOSE_CODES = setOf(1002, 1008, 1009)
        val RECONNECT_DELAYS_MS = longArrayOf(0, 250, 500, 1_000, 2_000)
    }
}
