package app.zenptt

import android.os.Process
import android.os.SystemClock
import android.util.Base64
import java.io.OutputStream
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Socket
import javax.net.SocketFactory
import org.json.JSONArray
import org.json.JSONObject

// Diagnostic only: retain the already encoded public stream bytes, so masking
// and compression cannot be confused with an application-message boundary.
internal class AndroidSocketWriteObserver(
    private val nowNs: () -> Long = { SystemClock.elapsedRealtimeNanos() },
    private val threadId: () -> Int = { Process.myTid() }
) {
    private data class Write(val socket: Int, val ordinal: Int, val bytes: ByteArray,
                             val tid: Int, var entered: Long = 0, var returned: Long = 0,
                             var outcome: String = "pending")
    private val lock = Any()
    private val writes = mutableListOf<Write>()
    private var chargedBytes = 0
    private var nextSocket = 0
    private var controlledSocket: Socket? = null
    private var failure: String? = null

    private fun probe(): Long = try { nowNs() } catch (_: Exception) {
        synchronized(lock) { if (failure == null) failure = "socket_write_observer_clock" }
        0L
    }

    // OkHttp's documented SocketFactory integration uses unconnected sockets.
    // Inheriting Socket keeps its real implementation, options, input and close.
    val factory: SocketFactory = object : SocketFactory() {
        override fun createSocket(): Socket {
            val id = synchronized(lock) { ++nextSocket }
            val socket = object : Socket() {
                private var observedOutput: OutputStream? = null
                @Synchronized override fun getOutputStream(): OutputStream {
                    val original = super.getOutputStream()
                    return observedOutput ?: observeOutput(id, original).also { observedOutput = it }
                }
            }
            synchronized(lock) { controlledSocket = socket }
            return socket
        }
        private fun connected(host: InetSocketAddress, local: InetSocketAddress? = null): Socket {
            val socket = createSocket()
            try {
                if (local != null) socket.bind(local)
                socket.connect(host)
                return socket
            } catch (error: Throwable) {
                try { socket.close() } catch (_: Exception) { }
                throw error
            }
        }
        override fun createSocket(host: String, port: Int): Socket = connected(InetSocketAddress(host, port))
        override fun createSocket(host: InetAddress, port: Int): Socket = connected(InetSocketAddress(host, port))
        override fun createSocket(host: String, port: Int, local: InetAddress, localPort: Int): Socket =
            connected(InetSocketAddress(host, port), InetSocketAddress(local, localPort))
        override fun createSocket(host: InetAddress, port: Int, local: InetAddress, localPort: Int): Socket =
            connected(InetSocketAddress(host, port), InetSocketAddress(local, localPort))
    }

    internal fun observeOutput(socket: Int, target: OutputStream): OutputStream = object : OutputStream() {
        override fun write(value: Int) = write(byteArrayOf(value.toByte()), 0, 1)
        override fun write(value: ByteArray, offset: Int, length: Int) {
            // Copy before the boundary probe. Never hold the observer lock over IO.
            val row = try {
                synchronized(lock) {
                    if (failure != null) null
                    else if (writes.size >= 8192 || length > 2 * 1024 * 1024 - chargedBytes) {
                        failure = "socket_write_observer_capacity"; null
                    } else {
                        val copy = value.copyOfRange(offset, offset + length)
                        Write(socket, writes.size + 1, copy, threadId()).also {
                            chargedBytes += copy.size
                            writes.add(it)
                        }
                    }
                }
            } catch (_: Exception) {
                synchronized(lock) { if (failure == null) failure = "socket_write_observer_failure" }
                null
            }
            val entered = probe()
            var succeeded = false
            try {
                target.write(value, offset, length)
                succeeded = true
            } finally {
                val returned = probe()
                if (row != null) synchronized(lock) {
                    row.entered = entered
                    row.returned = returned
                    row.outcome = if (succeeded) "returned" else "threw"
                }
            }
        }
        override fun flush() = target.flush()
        override fun close() = target.close()
    }

    // One idle connection makes the reversible experiment a socket-option contrast.
    // Read the actual value before mutation; an ambiguous control reply is not retried.
    data class NoDelayChange(val socket: Int, val before: Boolean, val after: Boolean,
                             val enteredElapsedNs: Long, val returnedElapsedNs: Long)

    fun setTcpNoDelay(expected: Boolean, enabled: Boolean): NoDelayChange {
        val socket = synchronized(lock) {
            check(nextSocket == 1) { "Socket option control requires one connection" }
            requireNotNull(controlledSocket)
        }
        check(socket.isConnected && !socket.isClosed) { "Socket option control requires a live connection" }
        val before = socket.tcpNoDelay
        check(before == expected) { "Socket option value differs before control" }
        val entered = nowNs()
        check(entered > 0)
        if (before != enabled) socket.tcpNoDelay = enabled
        val after = socket.tcpNoDelay
        val returned = nowNs()
        check(after == enabled && returned >= entered) { "Socket option control was not verified" }
        return NoDelayChange(1, before, after, entered, returned)
    }

    fun snapshot(): JSONObject {
        val (saved, error, charged) = synchronized(lock) { Triple(writes.map { it.copy() }, failure, chargedBytes) }
        return JSONObject().put("method", "public-socket-output-write-v1")
            .put("failure", error ?: JSONObject.NULL).put("charged_bytes", charged)
            .put("events", JSONArray(saved.map { row ->
                JSONObject().put("socket", row.socket).put("ordinal", row.ordinal)
                    .put("entered_elapsed_ns", if (row.outcome == "pending") JSONObject.NULL else row.entered)
                    .put("returned_elapsed_ns", if (row.outcome == "pending") JSONObject.NULL else row.returned)
                    .put("outcome", row.outcome).put("tid", row.tid).put("bytes", row.bytes.size)
                    .put("base64", Base64.encodeToString(row.bytes, Base64.NO_WRAP))
                    .put("sha256", V5CaptureTrace.packetHash(row.bytes))
            }))
    }
}
