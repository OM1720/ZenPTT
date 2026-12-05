package app.zenptt

import android.os.Process
import android.os.SystemClock
import android.util.Base64
import okhttp3.Request
import okhttp3.OkHttpClient
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import org.json.JSONArray
import org.json.JSONObject

private const val CALLBACK_BOUNDARY_METHOD = "public-listener-span-v1"

// Test-only wrapper around public OkHttp APIs. It never feeds protocol decisions.
internal class AndroidPublicSocketObserver(
    private val callbackThreadId: () -> Int = { Process.myTid() },
    private val nowNs: () -> Long = { SystemClock.elapsedRealtimeNanos() }
) {
    private val lock = Any()
    private data class Entry(val socket: Int, val event: String, val entered: Long, val returned: Long,
                             val binary: ByteString?, val text: String?, val accepted: Boolean?,
                             val callbackTid: Int?,
                             var delegateStarted: Long = 0, var delegateFinished: Long = 0,
                             var completionRecorded: Long = 0, var delegateSucceeded: Boolean = false)
    private val rows = mutableListOf<Entry>()
    private var bytes = 0
    private var failure: String? = null
    private var nextSocket = 0
    private var socketWrites: AndroidSocketWriteObserver? = null

    fun install(client: ZenWebSocketClient, writes: AndroidSocketWriteObserver? = null) {
        // The service owns its real client. Change only ZenPTT's existing factory
        // seam before connection; no private third-party transport hooks are used.
        val field = ZenWebSocketClient::class.java.getDeclaredField("webSocketFactory")
        field.isAccessible = true
        @Suppress("UNCHECKED_CAST")
        val existing = field.get(client) as (Request, WebSocketListener) -> WebSocket
        val original = if (writes == null) existing else {
            val httpField = ZenWebSocketClient::class.java.getDeclaredField("httpClient")
            httpField.isAccessible = true
            val http = httpField.get(client) as OkHttpClient
            check(http.socketFactory === javax.net.SocketFactory.getDefault()) {
                "Socket-write diagnostic requires the unchanged default socket implementation"
            }
            // Match ZenPTT's maintained factory configuration through public APIs.
            // The opt-in stream observer is never installed for ordinary acceptance.
            webSocketHttpClient(http, writes.factory)::newWebSocket
        }
        socketWrites = writes
        val observed: (Request, WebSocketListener) -> WebSocket = { request, listener ->
            if (writes != null) check(request.url.scheme == "http") { "Socket-write diagnostic requires cleartext test traffic" }
            val id = synchronized(lock) { ++nextSocket }
            val wrapper = PublicSocket(request, id)
            val actual = original(request, object : WebSocketListener() {
                override fun onOpen(webSocket: WebSocket, response: Response) {
                    wrapper.attach(webSocket)
                    record(id, "opened", nowNs(), nowNs())
                    listener.onOpen(wrapper, response)
                }
                override fun onMessage(webSocket: WebSocket, text: String) {
                    wrapper.attach(webSocket)
                    val at = nowNs()
                    // Legacy receive at/at fields retain the public-entry observation.
                    val entry = record(id, "receive_text", at, at, text = text)
                    val started = nowNs()
                    var succeeded = false
                    try {
                        listener.onMessage(wrapper, text)
                        succeeded = true
                    } finally {
                        completeReceive(entry, started, nowNs(), succeeded)
                    }
                }
                override fun onMessage(webSocket: WebSocket, value: ByteString) {
                    wrapper.attach(webSocket)
                    val at = nowNs()
                    // Legacy receive at/at fields retain the public-entry observation.
                    val entry = record(id, "receive_binary", at, at, binary = value)
                    val started = nowNs()
                    var succeeded = false
                    try {
                        listener.onMessage(wrapper, value)
                        succeeded = true
                    } finally {
                        completeReceive(entry, started, nowNs(), succeeded)
                    }
                }
                override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                    wrapper.attach(webSocket); listener.onClosing(wrapper, code, reason)
                }
                override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                    wrapper.attach(webSocket); listener.onClosed(wrapper, code, reason)
                }
                override fun onFailure(webSocket: WebSocket, error: Throwable, response: Response?) {
                    wrapper.attach(webSocket)
                    record(id, "failure", nowNs(), nowNs())
                    listener.onFailure(wrapper, error, response)
                }
            })
            wrapper.attach(actual)
            wrapper
        }
        field.set(client, observed)
        check(field.get(client) === observed) { "Public factory observation seam was not installed" }
    }

    fun reset() = synchronized(lock) { rows.clear(); bytes = 0; failure = null }
    fun snapshot(): JSONObject {
        // Completion fields change under this lock; export a detached immutable view.
        val (saved, error, charged) = synchronized(lock) { Triple(rows.map { it.copy() }, failure, bytes) }
        val events = saved.mapIndexed { index, entry ->
            JSONObject().put("ordinal", index + 1).put("socket", entry.socket).put("event", entry.event)
                .put("entered_elapsed_ns", entry.entered).put("returned_elapsed_ns", entry.returned).apply {
                    val raw = entry.binary?.toByteArray() ?: entry.text?.toByteArray(Charsets.UTF_8)
                    if (raw != null) put("base64", Base64.encodeToString(raw, Base64.NO_WRAP))
                        .put("sha256", V5CaptureTrace.packetHash(raw)).put("bytes", raw.size)
                    if (entry.accepted != null) put("accepted", entry.accepted)
                    if (entry.event == "receive_binary" || entry.event == "receive_text") {
                        put("callback_tid", entry.callbackTid)
                        val completed = entry.completionRecorded != 0L
                        put("delegate_started_elapsed_ns", if (completed) entry.delegateStarted else JSONObject.NULL)
                        put("delegate_finished_elapsed_ns", if (completed) entry.delegateFinished else JSONObject.NULL)
                        put("completion_recorded_elapsed_ns", if (completed) entry.completionRecorded else JSONObject.NULL)
                        put("delegate_outcome", if (!completed) "pending" else if (entry.delegateSucceeded) "returned" else "threw")
                    }
                }
        }
        return JSONObject().put("failure", error ?: JSONObject.NULL).put("charged_bytes", charged)
            .put("events", JSONArray(events)).put("callback_boundary_method", CALLBACK_BOUNDARY_METHOD)
            .apply { socketWrites?.let { put("socket_writes", it.snapshot()) } }
    }

    private fun record(socket: Int, event: String, entered: Long, returned: Long,
                       binary: ByteString? = null, text: String? = null, accepted: Boolean? = null): Entry? {
        // Observer saturation rejects evidence while the real client keeps running.
        return try {
            synchronized(lock) {
                if (failure != null) return null
                val charge = binary?.size?.toLong() ?: (text?.length?.toLong() ?: 0) * 3
                if (rows.size >= 30_000 || bytes.toLong() + charge > 16L * 1024 * 1024) {
                    failure = "public_socket_observer_capacity"; return null
                }
                val callbackTid = if (event == "receive_binary" || event == "receive_text") callbackThreadId() else null
                // ByteString and String are immutable; format/hash only on export.
                bytes += charge.toInt()
                Entry(socket, event, entered, returned, binary, text, accepted, callbackTid).also { rows.add(it) }
            }
        } catch (_: Exception) {
            synchronized(lock) { if (failure == null) failure = "public_socket_observer_failure" }
            null
        }
    }

    private fun completeReceive(entry: Entry?, started: Long, finished: Long, succeeded: Boolean) {
        if (entry == null) return
        try {
            synchronized(lock) {
                // A reset may detach this entry; its completion never mutates a new row.
                entry.delegateStarted = started
                entry.delegateFinished = finished
                entry.delegateSucceeded = succeeded
                // This final probe includes observer-lock waiting, excluding only release/return epilogue.
                entry.completionRecorded = nowNs()
            }
        } catch (_: Exception) {
            synchronized(lock) { if (failure == null) failure = "public_socket_observer_failure" }
        }
    }

    private inner class PublicSocket(private val originalRequest: Request, private val id: Int) : WebSocket {
        @Volatile private var actual: WebSocket? = null
        fun attach(value: WebSocket) {
            check(actual == null || actual === value)
            actual = value
        }
        override fun request(): Request = originalRequest
        override fun queueSize(): Long = requireNotNull(actual).queueSize()
        override fun send(text: String): Boolean {
            val target = requireNotNull(actual)
            val entered = nowNs()
            val result = target.send(text)
            val returned = nowNs()
            record(id, "send_text", entered, returned, text = text, accepted = result)
            return result
        }
        override fun send(value: ByteString): Boolean {
            val target = requireNotNull(actual)
            val entered = nowNs()
            val result = target.send(value)
            val returned = nowNs()
            record(id, "send_binary", entered, returned, binary = value, accepted = result)
            return result
        }
        override fun close(code: Int, reason: String?): Boolean = requireNotNull(actual).close(code, reason)
        override fun cancel() = requireNotNull(actual).cancel()
    }
}
