package app.zenptt

import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.ConcurrentLinkedQueue
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicBoolean
import android.util.Base64
import android.util.Log
import android.os.Process
import java.io.File
import java.io.FileOutputStream
import androidx.test.platform.app.InstrumentationRegistry

// Capture only. The external tail marker, wire ledger and assessor supply the verdict.
internal class ProtocolV5CaptureObserver : AutoCloseable {
    private val count = AtomicInteger()
    private val records = ConcurrentLinkedQueue<Map<String, Any>>()
    private val closed = AtomicBoolean()
    private val subscription = V5CaptureTrace.install { record ->
        check(count.incrementAndGet() <= 25000) { "Capture trace capacity exceeded" }
        records.add(record)
    }

    fun snapshot(): String = JSONObject().apply {
        put("media_protocol", "zenptt.v5")
        put("observer", "AudioRecord-to-producer-F")
        put("dropped_events", V5CaptureTrace.droppedEvents())
        put("observer_closed", closed.get())
        put("events", JSONArray(records.sortedBy { it["ordinal"] as Long }.map { JSONObject(it) }))
    }.toString()

    @Synchronized override fun close() {
        subscription.close()
        closed.set(true)
    }
}

// Originals from existing instrumentation cases, consumed by the offline assessor.
internal fun retainNativeAndroid(name: String, value: JSONObject) {
    check(name.matches(Regex("[A-Z]{1,16}")))
    value.put("media_protocol", "zenptt.v5")
    value.put("observer_pid", Process.myPid())
    val raw = value.toString().toByteArray(Charsets.UTF_8)
    check(raw.size <= 2_000_000)
    val hash = V5CaptureTrace.packetHash(raw)
    val directory = File(InstrumentationRegistry.getInstrumentation().targetContext.filesDir, "native-observations")
    check(directory.mkdirs() || directory.isDirectory)
    val file = File(directory, "$name.json")
    check(file.createNewFile()) { "Native original already exists" }
    FileOutputStream(file).use { output -> output.write(raw); output.fd.sync() }
    // Log only the binding after close; large PCM reports can overflow logd.
    Log.i("TestRunner", "V5_NATIVE_${name}_FILE $hash ${raw.size} ${Process.myPid()}")
}

internal fun nativePcm(frames: List<ByteArray>): JSONArray = JSONArray(frames.map { bytes ->
    JSONObject().put("base64", Base64.encodeToString(bytes, Base64.NO_WRAP))
        .put("sha256", V5CaptureTrace.packetHash(bytes))
})

// Preserve actual coordinator failure context before teardown changes state.
internal fun nativeCoordinatorState(model: ChannelViewModel): JSONObject {
    val state = model.state.value
    return JSONObject().put("status", state.status.name)
        .put("connection_detail", state.connectionDetail ?: JSONObject.NULL)
        .put("ptt_error", state.pttError ?: JSONObject.NULL)
        .put("receive_failure", state.receiveFailure?.let {
            JSONObject().put("phase", it.phase).put("incarnation", it.incarnationId).put("burst", it.burstId)
                .put("first", it.firstSequence).put("next", it.nextSequence).put("cause", it.cause)
        } ?: JSONObject.NULL)
}
