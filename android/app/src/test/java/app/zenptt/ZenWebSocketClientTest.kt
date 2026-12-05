// Transport callbacks and deadlines are driven exclusively by the coroutine test scheduler.
package app.zenptt

import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.*
import okhttp3.*
import okio.ByteString
import kotlinx.serialization.json.*
import org.junit.Assert.*
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class ZenWebSocketClientTest {
    private class Socket(private val req: Request) : WebSocket {
        val text = mutableListOf<String>(); val binary = mutableListOf<ByteString>()
        val closes = mutableListOf<Int>(); var canceled = 0; var bytes = 0L
        var onQueueSize: () -> Unit = {}
        override fun request() = req
        override fun queueSize(): Long { onQueueSize(); return bytes }
        override fun send(text: String): Boolean { this.text += text; return true }
        override fun send(bytes: ByteString): Boolean { binary += bytes; return true }
        override fun close(code: Int, reason: String?): Boolean { closes += code; return true }
        override fun cancel() { canceled++ }
    }
    private data class Open(val request: Request, val listener: WebSocketListener, val socket: Socket) {
        fun activate(protocol: String = "zenptt.v5") = listener.onOpen(socket, Response.Builder().request(request).protocol(Protocol.HTTP_1_1).code(101).message("Switching Protocols").header("Sec-WebSocket-Protocol", protocol).build())
        fun text(value: String) = listener.onMessage(socket, value)
        fun fail() = listener.onFailure(socket, IllegalStateException("offline"), null)
        fun pong() {
            val p = Json.parseToJsonElement(socket.text.last { it.contains("\"type\":\"ping\"") }).jsonObject
            text("""{"type":"pong","id":${p["id"]},"client_send_ms":${p["client_send_ms"]},"server_receive_ms":${p["client_send_ms"]},"server_send_ms":${p["client_send_ms"]}}""")
        }
    }
    private class Listener : ConnectionListener {
        val events = mutableListOf<ControlEvent>(); var reconnects = 0; var audio = 0
        val trace = mutableListOf<Pair<String, Map<String, Any>>>()
        override fun onControl(event: ControlEvent) { events += event }
        override fun onAudio(message: ByteArray) { audio++ }
        override fun onReconnecting(attempt: Int) { reconnects++ }
        override fun onConnectionError() = Unit
        override fun onConnectionTrace(event: String, values: Map<String, Any>) { trace += event to values }
    }
    private class Harness(val scope: TestScope) {
        var failNextDial = false
        var elapsedOffset = 0L
        val opens = mutableListOf<Open>(); val listener = Listener()
        val client = ZenWebSocketClient(scope = scope.backgroundScope, elapsedRealtimeMs = { scope.testScheduler.currentTime + elapsedOffset }, reconnectJitterMs = { 0 },
            webSocketFactory = { req, listener ->
                if (failNextDial) { failNextDial = false; throw IllegalStateException("dial failed") }
                Socket(req).also { opens += Open(req, listener, it) } })
        fun open(channel: String = "ROOM.1"): Open { client.connect("ws://example.test", channel, listener); return opens.last().also { it.activate() } }
    }
    private fun snapshot(generation: Int = 1, token: String? = null): String {
        val original = v5Fixture("controls.json").jsonArray.map { it.jsonObject }.single { it["id"]?.jsonPrimitive?.content == "server.snapshot.valid" }.getValue("expected").jsonObject
        return JsonObject(original + ("generation" to JsonPrimitive(generation)) + (if (token == null) emptyMap() else mapOf("resume_token" to JsonPrimitive(token)))).toString()
    }

    @Test fun latePongAndTimerReportOnlyTheFirstTimeoutAndConfirmResume() = runTest {
        for (latePongFirst in listOf(true, false)) {
            val h = Harness(this)
            try {
                val first = h.open()
                first.text(snapshot())
                first.pong()
                runCurrent()
                advanceTimeBy(500)
                runCurrent()
                val ping = first.socket.text.map { Json.parseToJsonElement(it).jsonObject }
                    .last { it["type"]?.jsonPrimitive?.content == "ping" }
                if (latePongFirst) {
                    h.elapsedOffset = 1001
                } else {
                    advanceTimeBy(1001)
                    runCurrent()
                }
                first.pong()
                first.fail()
                runCurrent()
                assertEquals(2, h.opens.size)
                val replacement = h.opens.last()
                replacement.activate()
                replacement.text(snapshot(generation = 2))
                val timeout = h.listener.trace.single { it.second["reason"] == "pong_timeout" }.second
                assertEquals("late_pong".takeIf { latePongFirst }, timeout["kind"])
                assertEquals(ping.getValue("id").jsonPrimitive.int, timeout["operation"])
                assertEquals(ping.getValue("client_send_ms").jsonPrimitive.long, timeout["pingSent"])
                assertEquals(1001L, timeout["waitMs"])
                assertEquals(0L, timeout["rtt"])
                assertEquals(listOf("send" to "select", "transport" to "complete"), h.listener.trace
                    .filter { it.second["kind"] == "resume" && it.second["generation"] == 2 }
                    .map { it.first to it.second["action"] })
            } finally { h.client.disconnect() }
        }
    }

    @Test fun timelyPongWithInvalidSampleCompletesExchangeAndLogsClockRefusal() = runTest {
        val h = Harness(this)
        try {
            val first = h.open()
            first.text("""{"type":"pong","id":0,"client_send_ms":0,"server_receive_ms":0,"server_send_ms":1}""")
            assertEquals(0, h.client.pendingPingCount())
            assertTrue(h.listener.trace.any { it.first == "clock" && it.second["action"] == "refuse" })
            advanceTimeBy(500)
            runCurrent()
            assertEquals(1, h.client.pendingPingCount())
            assertFalse(h.listener.trace.any { it.second["reason"] == "pong_timeout" })
        } finally { h.client.disconnect() }
    }
    @Test fun newTargetUsesDefaultHeartbeatBeforeItsSnapshot() = runTest {
        val h = Harness(this)
        try {
            val first = h.open()
            val custom = snapshot().replace("\"resume_window_ms\":3000", "\"resume_window_ms\":300")
            assertNotEquals(snapshot(), custom)
            first.text(custom)
            assertTrue(h.listener.events.any { it is ControlEvent.Snapshot })
            val next = h.open("OTHER")
            advanceTimeBy(101)
            runCurrent()
            assertEquals(0, next.socket.canceled)
            advanceTimeBy(900)
            runCurrent()
            assertEquals(1, next.socket.canceled)
        } finally { h.client.disconnect() }
    }

    @Test fun snapshotChannelMustMatchJoinAndResume() = runTest {
        for (resume in listOf(false, true)) {
            for (name in listOf("ROOM.1", "BAD..ROOM", "OTHER")) {
                val h = Harness(this)
                try {
                    val first = h.open("room.1")
                    val active = if (resume) {
                        first.text(snapshot()); first.fail(); runCurrent()
                        h.opens.last().also { it.activate() }
                    } else first
                    val before = h.listener.events.size
                    active.text(snapshot(if (resume) 2 else 1).replace("ROOM.1", name))
                    runCurrent()
                    val accepted = name == "ROOM.1"
                    assertEquals(name, accepted, h.listener.events.drop(before).any { it is ControlEvent.Snapshot })
                    assertEquals(name, accepted, h.client.listen(0, 0))
                    assertEquals(name, accepted, active.socket.text.any { it.contains("\"type\":\"listen\"") })
                } finally { h.client.disconnect() }
            }
        }
    }

    @Test fun snapshotChannelSyntaxIsCheckedByParser() {
        assertTrue(ControlProtocol.parse(snapshot()) is ControlEvent.Snapshot)
        assertThrows(IllegalArgumentException::class.java) { ControlProtocol.parse(snapshot().replace("ROOM.1", "BAD..ROOM")) }
    }

    @Test fun privateEchoSnapshotMatchesJoin() = runTest {
        val h = Harness(this)
        try {
            val socket = h.open("ECHO")
            assertTrue(socket.socket.text.contains(ControlProtocol.joinEcho()))
            socket.text(snapshot().replace("ROOM.1", "ECHO"))
            assertTrue(h.client.listen(0, 0))
        } finally { h.client.disconnect() }
    }

    @Test fun negotiatedV4IsRejectedWithoutJoining() = runTest {
        val h = Harness(this)
        h.client.connect("ws://example.test", "ROOM.1", h.listener)
        val o = h.opens.single(); o.activate("zenptt.v4")
        assertTrue(o.socket.text.isEmpty()); assertEquals(1, o.socket.canceled)
        h.client.disconnect()
    }
    @Test fun synchronousDialFailureConsumesItsGeneration() = runTest {
        val h = Harness(this); val first = h.open(); first.text(snapshot())
        h.failNextDial = true; first.fail(); runCurrent()
        assertEquals(1, h.opens.size)
        advanceTimeBy(250); runCurrent()
        h.opens.last().activate()
        assertTrue(h.opens.last().socket.text.any { it.contains("\"generation\":3") })
        h.client.disconnect()
    }
    @Test fun immediatePingPrecedesJoinAndOnlyMatchingPongUnblocksRequest() = runTest {
        val h = Harness(this); val o = h.open()
        assertEquals("zenptt.v5", o.request.header("Sec-WebSocket-Protocol"))
        assertTrue(o.socket.text[0].contains("\"type\":\"ping\"")); assertEquals(ControlProtocol.join("ROOM.1"), o.socket.text[1])
        o.text(snapshot()); assertTrue(h.client.requestPtt("1")); assertFalse(o.socket.text.any { it.contains("ptt_request") })
        o.text("""{"type":"pong","id":99,"client_send_ms":0,"server_receive_ms":0,"server_send_ms":0}""")
        assertEquals(1, h.client.pendingPingCount()); o.pong()
        assertTrue(o.socket.text.any { it.contains("\"request_seq\":1") }); assertEquals(0, h.client.pendingPingCount()); h.client.disconnect()
    }
    @Test fun otherInboundTrafficDoesNotSatisfyPongAndTimeoutIsStrict() = runTest {
        val h = Harness(this); val o = h.open(); o.text(snapshot()); runCurrent()
        advanceTimeBy(1000); runCurrent()
        assertEquals(0, o.socket.canceled); assertEquals(1, h.client.pendingPingCount())
        o.text("""{"type":"burst_started","burst_id":"00112233-4455-6677-8899-aabbccddeeff","burst_index":0}""")
        advanceTimeBy(1); runCurrent()
        assertEquals(1, o.socket.canceled); assertEquals(2, h.opens.size); h.client.disconnect()
    }
    @Test fun timelyLatePongStartsAnOverdueNextPingImmediately() = runTest {
        val h = Harness(this); val o = h.open(); o.text(snapshot()); runCurrent(); advanceTimeBy(1000)
        o.pong(); assertEquals(2, o.socket.text.count { it.contains("\"type\":\"ping\"") }); h.client.disconnect()
    }
    @Test fun lostSnapshotAndFailedDialBothConsumeReservedGenerations() = runTest {
        val h = Harness(this); val first = h.open(); first.text(snapshot()); first.pong(); first.fail(); runCurrent()
        val lost = h.opens.last(); lost.activate(); assertTrue(lost.socket.text.any { it.contains("\"generation\":2") }); lost.fail(); runCurrent(); advanceTimeBy(250); runCurrent()
        val failedDial = h.opens.last(); failedDial.fail(); runCurrent(); advanceTimeBy(500); runCurrent()
        val replacement = h.opens.last(); replacement.activate()
        assertTrue(replacement.socket.text.any { it.contains("\"generation\":4") }); h.client.disconnect()
    }
    @Test fun resumeRejectionRequiresAnotherTransportAndCannotReuseSnapshot() = runTest {
        val h = Harness(this); h.open().also { it.text(snapshot()); it.fail() }; runCurrent()
        val resumed = h.opens.last(); resumed.activate(); resumed.text("""{"type":"resume_rejected","reason":"expired"}"""); runCurrent()
        assertFalse(resumed.socket.text.any { it.contains("\"type\":\"join\"") }); assertEquals(1, resumed.socket.canceled)
        advanceTimeBy(250); runCurrent()
        val fresh = h.opens.last(); fresh.activate(); assertTrue(fresh.socket.text.any { it.contains("\"type\":\"join\"") }); h.client.disconnect()
    }
    @Test fun mismatchedResumeIdentityIsRejectedBeforeDelivery() = runTest {
        val h = Harness(this); h.open().also { it.text(snapshot()); it.fail() }; runCurrent()
        val resumed = h.opens.last(); resumed.activate(); resumed.text(snapshot(2, "different")); runCurrent()
        assertEquals(1, h.listener.events.filterIsInstance<ControlEvent.Snapshot>().size); assertEquals(1, resumed.socket.canceled); h.client.disconnect()

        val freshHarness = Harness(this)
        val fresh = freshHarness.open()
        val invalid = Json.parseToJsonElement(snapshot()).jsonObject.toMutableMap()
        invalid["floor"] = buildJsonObject {
            put("burst_id", "00112233-4455-6677-8899-aabbccddeeff")
            put("burst_index", 0)
            put("owned", true)
            put("granted_at_ms", 0)
            put("lease_expires_at_ms", 3000)
            put("burst_deadline_ms", 60000)
        }
        fresh.text(JsonObject(invalid).toString())
        assertTrue(freshHarness.listener.events.isEmpty())
        assertFalse(freshHarness.listener.trace.any { it.second["action"] == "complete" })
        freshHarness.client.disconnect()
    }
    @Test fun peerCloseIsAcknowledgedAndCompletionUsesExistingReconnectPath() = runTest {
        for ((received, reply) in listOf(1012 to 1012, 1013 to 1013, 1005 to 1001)) {
            val h = Harness(this); val first = h.open(); first.text(snapshot())
            first.listener.onClosing(first.socket, received, "peer restart")
            assertEquals(listOf(reply), first.socket.closes)
            assertEquals(1, h.opens.size)
            first.listener.onClosed(first.socket, received, "peer restart"); runCurrent()
            assertEquals(2, h.opens.size)
            val next = h.opens.last(); next.activate()
            assertTrue(next.socket.text.any { it.contains("\"generation\":2") })
            h.client.disconnect()
        }
        for (code in listOf(1002, 1008, 1009)) {
            val h = Harness(this)
            val first = h.open()
            first.text(snapshot())
            first.listener.onClosing(first.socket, code, "")
            first.listener.onClosed(first.socket, code, "")
            first.fail()
            runCurrent()
            assertEquals(1, h.opens.size)
            assertEquals(1, h.listener.trace.count { it.second["code"] == code })
            val fresh = h.open()
            assertTrue(fresh.socket.text.any { it.contains("\"type\":\"join\"") })
            h.client.disconnect()
        }
    }
    @Test fun stalePeerCloseAcknowledgesOnlyItsSocketWithoutAffectingReplacement() = runTest {
        val h = Harness(this); val first = h.open(); first.text(snapshot()); first.fail(); runCurrent()
        val next = h.opens.last(); next.activate(); next.text(snapshot(2))
        val events = h.listener.events.size
        first.text("""{"type":"resume_rejected","reason":"expired"}""")
        first.listener.onClosing(first.socket, 1012, "stale peer restart")
        first.listener.onClosed(first.socket, 1012, "stale peer restart"); runCurrent()
        assertEquals(listOf(1012), first.socket.closes)
        assertTrue(next.socket.closes.isEmpty()); assertEquals(2, h.opens.size)
        assertEquals(events, h.listener.events.size)
        next.text("""{"type":"resume_rejected","reason":"expired"}""")
        runCurrent()
        val third = h.opens.last(); third.activate()
        assertTrue(third.socket.text.any { it.contains("\"generation\":3") })
        assertTrue(h.listener.events.none { it is ControlEvent.ResumeRejected })
        third.text("""{"type":"error","code":"not_joined","message":"Join a channel first"}""")
        advanceTimeBy(250); runCurrent()
        val fourth = h.opens.last(); fourth.activate()
        assertTrue(fourth.socket.text.any { it.contains("\"generation\":4") })
        h.client.disconnect()
    }
    @Test fun abandonedTransportCallbacksCannotAffectReplacement() = runTest {
        val h = Harness(this); val first = h.open(); first.text(snapshot()); first.fail(); runCurrent()
        val next = h.opens.last(); next.activate(); next.text(snapshot(2))
        val count = h.listener.events.size
        first.text(snapshot()); first.listener.onMessage(first.socket, ByteString.of(1)); first.fail()
        assertEquals(count, h.listener.events.size); assertEquals(0, h.listener.audio); assertEquals(2, h.opens.size); h.client.disconnect()
    }
    @Test fun pauseRequiresCapacityNotificationAndDoesNotSendIntentionalLeave() = runTest {
        val h = Harness(this); val first = h.open(); first.text(snapshot()); first.pong(); h.client.pauseIntake(); runCurrent()
        assertEquals(0, first.socket.canceled); assertEquals(listOf(1001), first.socket.closes); assertEquals(1, h.opens.size)
        first.fail(); advanceTimeBy(5000); runCurrent(); assertEquals(1, h.opens.size)
        h.client.resumeIntake(); runCurrent(); assertEquals(2, h.opens.size); h.client.disconnect()
    }
    @Test fun byteQueueLimitAndExplicitDisconnectRemainBounded() = runTest {
        val h = Harness(this); val o = h.open(); o.text(snapshot()); o.pong(); o.socket.bytes = 8192
        assertFalse(h.client.sendAudio(byteArrayOf(1))); o.socket.bytes = 0
        assertTrue(h.client.sendAudio(byteArrayOf(1))); h.client.disconnect(); assertEquals(listOf(1000), o.socket.closes)
        runCurrent(); advanceTimeBy(1000); runCurrent(); assertEquals(1, o.socket.canceled)
    }
    @Test fun readinessFailureAbandonsWithoutWaitingForClose() = runTest {
        val h = Harness(this); val first = h.open(); first.pong(); runCurrent()
        advanceTimeBy(500); runCurrent(); first.pong()
        first.fail(); runCurrent(); assertEquals(2, h.opens.size); h.client.disconnect()
    }

    @Test fun expiryIsCheckedAfterQueueCallbacksAtInclusivePublicSendBoundary() = runTest {
        for (age in listOf(4999L, 5000L, 5001L)) {
            val h = Harness(this); val o = h.open(); o.text(snapshot())
            var now = 0L
            o.socket.onQueueSize = { now = age }
            try {
                val sent = h.client.sendAudio(byteArrayOf(1)) { now <= 5000 }
                assertEquals("age=$age", age <= 5000, sent)
                assertEquals(if (age <= 5000) 1 else 0, o.socket.binary.size)
            } finally { h.client.disconnect() }
        }
    }

    @Test fun repeatedListenIsIdempotentAndDifferentActiveCursorReplacesTransport() = runTest {
        val h = Harness(this); val first = h.open(); first.text(snapshot())
        try {
            assertTrue(h.client.listen(0, 0)); assertTrue(h.client.listen(0, 0))
            assertEquals(1, first.socket.text.count { it.contains("\"type\":\"listen\"") })
            first.text("""{"type":"listen_reset","burst_index":0,"next_sequence":0,"reason":"not_eligible"}""")
            assertTrue(h.client.listen(0, 0))
            assertEquals(2, first.socket.text.count { it.contains("\"type\":\"listen\"") })
            assertFalse(h.client.listen(0, 1)); runCurrent()
            assertEquals(1, first.socket.canceled)
            assertEquals(2, h.opens.size)
            val replacement = h.opens.last(); replacement.activate(); replacement.text(snapshot(2))
            assertTrue(h.client.listen(0, 1))
            assertTrue(replacement.socket.text.last().contains("\"next_sequence\":1"))
            val count = h.listener.events.size
            first.text("""{"type":"listen_reset","burst_index":0,"next_sequence":0,"reason":"not_eligible"}""")
            assertEquals(count, h.listener.events.size)
        } finally { h.client.disconnect() }
    }

    @Test fun finalQueueCallbackCannotSendBinaryOnAnAbandonedTransport() = runTest {
        val h = Harness(this); val o = h.open(); o.text(snapshot())
        var reads = 0
        o.socket.onQueueSize = { if (++reads == 2) h.client.disconnect() }
        assertFalse(h.client.sendAudio(byteArrayOf(1)) { true })
        assertTrue(o.socket.binary.isEmpty())
    }
}

class WebSocketSocketPolicyTest {
    // Controlled Socket methods never open a network descriptor.
    private class OptionSocket(
        val setFailure: java.net.SocketException? = null,
        val getFailure: java.net.SocketException? = null,
        val closeFailure: java.net.SocketException? = null,
        val acceptOption: Boolean = true,
    ) : java.net.Socket() {
        var option = false
        var closes = 0
        override fun setTcpNoDelay(on: Boolean) {
            setFailure?.let { throw it }
            option = on && acceptOption
        }
        override fun getTcpNoDelay(): Boolean {
            getFailure?.let { throw it }
            return option
        }
        override fun close() { closes++; closeFailure?.let { throw it } }
    }
    private class Factory(val make: () -> OptionSocket = { OptionSocket() }) : javax.net.SocketFactory() {
        val calls = mutableListOf<List<Any?>>()
        val created = mutableListOf<OptionSocket>()
        private fun create(vararg args: Any?): java.net.Socket {
            calls.add(args.toList())
            return make().also { created.add(it) }
        }
        override fun createSocket() = create()
        override fun createSocket(host: String?, port: Int) = create(host, port)
        override fun createSocket(host: String?, port: Int, local: java.net.InetAddress?, localPort: Int) =
            create(host, port, local, localPort)
        override fun createSocket(host: java.net.InetAddress?, port: Int) = create(host, port)
        override fun createSocket(host: java.net.InetAddress?, port: Int, local: java.net.InetAddress?, localPort: Int) =
            create(host, port, local, localPort)
    }
    private fun policy(factory: Factory) =
        webSocketHttpClient(OkHttpClient.Builder().socketFactory(factory).build()).socketFactory

    @Test fun websocketClonePreservesHttpConfigurationAndEveryFactoryOverload() {
        val factory = Factory()
        val http = OkHttpClient.Builder().socketFactory(factory)
            .pingInterval(3, java.util.concurrent.TimeUnit.SECONDS)
            .callTimeout(1234, java.util.concurrent.TimeUnit.MILLISECONDS).build()
        val client = webSocketHttpClient(http)
        assertSame(factory, http.socketFactory)
        assertEquals(3000, http.pingIntervalMillis)
        assertEquals(0, client.pingIntervalMillis)
        assertEquals(http.callTimeoutMillis, client.callTimeoutMillis)
        assertSame(http.eventListenerFactory, client.eventListenerFactory)
        assertSame(http.dispatcher, client.dispatcher)
        assertSame(http.connectionPool, client.connectionPool)
        val address = java.net.InetAddress.getByAddress(byteArrayOf(127, 0, 0, 1))
        client.socketFactory.createSocket()
        client.socketFactory.createSocket("example.test", 443)
        client.socketFactory.createSocket("example.test", 443, address, 1234)
        client.socketFactory.createSocket(address, 443)
        client.socketFactory.createSocket(address, 443, address, 1234)
        assertEquals(listOf<List<Any?>>(emptyList(), listOf("example.test", 443),
            listOf("example.test", 443, address, 1234), listOf(address, 443),
            listOf(address, 443, address, 1234)), factory.calls)
        assertEquals(5, factory.created.size)
        assertTrue(factory.created.all { it.option && it.closes == 0 })
    }

    @Test fun optInObserverFactoryUsesTheSameSocketPolicy() {
        val original = Factory(); val observed = Factory()
        val http = OkHttpClient.Builder().socketFactory(original).build()
        webSocketHttpClient(http, observed).socketFactory.createSocket()
        assertTrue(original.calls.isEmpty())
        assertEquals(1, observed.created.size)
        assertTrue(observed.created.single().option)
        assertSame(original, http.socketFactory)
    }

    @Test fun delegateCreationFailureIsPreserved() {
        val error = java.net.SocketException("creation failed")
        val factory = Factory { throw error }
        val caught = assertThrows(java.net.SocketException::class.java) { policy(factory).createSocket() }
        assertSame(error, caught); assertTrue(factory.created.isEmpty())
        assertEquals(1, factory.calls.size)
    }

    @Test fun setterFailureClosesTheNewSocketAndPreservesTheError() {
        val error = java.net.SocketException("option failed")
        val socket = OptionSocket(setFailure = error)
        assertSame(error, assertThrows(java.net.SocketException::class.java) { policy(Factory { socket }).createSocket() })
        assertEquals(1, socket.closes)
    }

    @Test fun getterFailureClosesTheNewSocketAndPreservesTheError() {
        val error = java.net.SocketException("get option failed")
        val socket = OptionSocket(getFailure = error)
        assertSame(error, assertThrows(java.net.SocketException::class.java) { policy(Factory { socket }).createSocket() })
        assertEquals(1, socket.closes)
    }

    @Test fun anOptionThatDidNotEnableCannotEscapeTheFactory() {
        val socket = OptionSocket(acceptOption = false)
        assertThrows(java.net.SocketException::class.java) { policy(Factory { socket }).createSocket() }
        assertEquals(1, socket.closes)
    }

    @Test fun closingFailureDoesNotReplaceTheOptionFailure() {
        val error = java.net.SocketException("option failed")
        val closing = java.net.SocketException("close failed")
        val socket = OptionSocket(setFailure = error, closeFailure = closing)
        assertSame(error, assertThrows(java.net.SocketException::class.java) { policy(Factory { socket }).createSocket() })
        assertArrayEquals(arrayOf(closing), error.suppressed)
        assertEquals(1, socket.closes)
    }

    @Test fun sameClosingFailureCannotTriggerSelfSuppression() {
        val error = java.net.SocketException("option and close failed")
        val socket = OptionSocket(setFailure = error, closeFailure = error)
        assertSame(error, assertThrows(java.net.SocketException::class.java) { policy(Factory { socket }).createSocket() })
        assertTrue(error.suppressed.isEmpty())
        assertEquals(1, socket.closes)
    }
}
