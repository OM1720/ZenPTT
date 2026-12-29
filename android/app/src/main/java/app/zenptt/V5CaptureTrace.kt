// Provides timestamped v5 audio lifecycle events and packet hashes for instrumentation.

package app.zenptt

import android.os.SystemClock
import java.security.MessageDigest
import java.util.concurrent.atomic.AtomicLong

// Installed only by an explicit instrumentation observer. No production storage or uploader.
internal object V5CaptureTrace {
    private val identities = AtomicLong()
    private val ordinal = AtomicLong()
    private val dropped = AtomicLong()
    @Volatile private var observer: ((Map<String, Any>) -> Unit)? = null
    private var clock: () -> Long = SystemClock::elapsedRealtime

    @Synchronized fun install(nowMs: () -> Long = SystemClock::elapsedRealtime,
                             sink: (Map<String, Any>) -> Unit): AutoCloseable {
        check(observer == null) { "A capture observer is already installed" }
        ordinal.set(0)
        dropped.set(0)
        clock = nowMs
        observer = sink
        return AutoCloseable { synchronized(this) { if (observer === sink) observer = null } }
    }

    fun nextCaptureId(): Long = identities.incrementAndGet()
    fun droppedEvents(): Long = dropped.get()

    fun emit(event: String, fields: () -> Map<String, Any> = { emptyMap() }) {
        if (observer == null) return
        synchronized(this) {
            val sink = observer ?: return
            runCatching {
                sink(fields() + mapOf("event" to event, "ordinal" to ordinal.incrementAndGet(),
                    "elapsed_ms" to clock()))
            }.onFailure { dropped.incrementAndGet() }
        }
    }

    fun packetHash(packet: ByteArray): String {
        val digest = MessageDigest.getInstance("SHA-256").digest(packet)
        val hex = "0123456789abcdef"
        val result = CharArray(digest.size * 2)
        digest.forEachIndexed { index, byte ->
            val value = byte.toInt() and 0xff
            result[index * 2] = hex[value ushr 4]
            result[index * 2 + 1] = hex[value and 0xf]
        }
        return result.concatToString()
    }
}
