package app.zenptt

import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.ServiceConnection
import android.os.IBinder
import androidx.test.platform.app.InstrumentationRegistry
import java.io.File
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlinx.serialization.json.*
import org.junit.Test
import org.junit.Assume.assumeTrue

// Explicit external adapters remain separate from the full functional suite.
class DiagnosticsSnapshotTest {
    @Test fun controlNativeClient() {
        if (InstrumentationRegistry.getArguments().containsKey("phoneChannel")) {
            observePhoneSession()
            return
        }
        assumeTrue("External controller requires explicit job/channel arguments",
            InstrumentationRegistry.getArguments().getString("acceptanceJob") != null &&
                InstrumentationRegistry.getArguments().getString("acceptanceChannel") != null)
        AndroidAcceptanceObserver.control()
    }

    @Test fun saveCurrentQueue() {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        val context = instrumentation.targetContext
        val arguments = InstrumentationRegistry.getArguments()
        assumeTrue("Snapshot adapter requires job/build arguments",
            arguments.getString("diagnosticsJob") != null && arguments.getString("diagnosticsBuild") != null)
        val job = requireNotNull(arguments.getString("diagnosticsJob"))
        val build = requireNotNull(arguments.getString("diagnosticsBuild"))
        saveDiagnosticQueue(context, job, build)
    }
}

// flags=0 observes an existing service; export never starts it or collection.
internal fun saveDiagnosticQueue(context: Context, job: String, build: String): Boolean {
    require(listOf(job, build).all { it.matches(Regex("[A-Za-z0-9._-]{1,80}")) })
    val ready = CountDownLatch(1)
    var service: PttForegroundService? = null
    val connection = object : ServiceConnection {
        override fun onServiceConnected(name: ComponentName?, binder: IBinder?) {
            service = (binder as? PttForegroundService.LocalBinder)?.service
            ready.countDown()
        }
        override fun onServiceDisconnected(name: ComponentName?) { service = null }
    }
    val bound = context.bindService(Intent(context, PttForegroundService::class.java), connection, 0)
    try {
        if (bound) check(ready.await(5, TimeUnit.SECONDS)) { "Diagnostic service binding did not complete" }
        val snapshot = service?.diagnosticSnapshot()
        val header = buildJsonObject {
            put("jobId", job); put("buildId", build); put("available", snapshot != null)
        }.toString().dropLast(1)
        // The immutable queue is already JSON; export must not parse and rebuild it during voice.
        File(context.filesDir, "diagnostics-snapshot.json").writeText(
            header + ",\"snapshot\":" + (snapshot ?: "null") + "}",
        )
        return snapshot != null
    } finally {
        if (bound) context.unbindService(connection)
    }
}
