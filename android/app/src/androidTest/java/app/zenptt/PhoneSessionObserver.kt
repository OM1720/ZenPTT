package app.zenptt

import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.ServiceConnection
import android.os.Bundle
import android.os.IBinder
import android.os.SystemClock
import android.util.Base64
import androidx.test.core.app.ActivityScenario
import androidx.test.platform.app.InstrumentationRegistry
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import org.json.JSONArray
import org.json.JSONObject

// Observe the ordinary UI and service using the operator's preselected test channel.
internal fun observePhoneSession() {
    val instrumentation = InstrumentationRegistry.getInstrumentation()
    val context = instrumentation.targetContext
    val room = requireNotNull(InstrumentationRegistry.getArguments().getString("phoneChannel"))
    require(room.matches(Regex("FIELD[.][A-Z0-9]{4,12}")))
    check(SharedPreferencesConnectionPreferences(context).loadLastChannel() == room)
    val connected = CountDownLatch(1)
    lateinit var service: PttForegroundService
    val binding = object : ServiceConnection {
        override fun onServiceConnected(name: ComponentName, binder: IBinder) {
            service = (binder as PttForegroundService.LocalBinder).service
            connected.countDown()
        }
        override fun onServiceDisconnected(name: ComponentName) = Unit
    }
    check(context.bindService(Intent(context, PttForegroundService::class.java), binding, Context.BIND_AUTO_CREATE))
    try {
        check(connected.await(5, TimeUnit.SECONDS))
        val model = PttForegroundService::class.java.getDeclaredField("session").apply { isAccessible = true }.get(service)
        val client = ChannelViewModel::class.java.getDeclaredField("connection").apply { isAccessible = true }.get(model)
        val wire = AndroidPublicSocketObserver()
        wire.install(client as ZenWebSocketClient)
        val bursts = linkedMapOf<String, MutableList<String>>()
        val deadline = SystemClock.elapsedRealtime() + 180_000
        V5CaptureTrace.install { row ->
            if (row["event"] == "device_consumed_callback") synchronized(bursts) {
                val hashes = bursts.getOrPut(row.getValue("burst_id") as String) { mutableListOf() }
                check((row.getValue("head") as Number).toLong() >= (row.getValue("boundary") as Number).toLong())
                check(hashes.size < 250)
                hashes.add(row.getValue("packet_sha256") as String)
            }
        }.use {
            ActivityScenario.launch(MainActivity::class.java).use {
                while (service.state.value.currentChannel != room || service.state.value.status != SessionStatus.Ready) {
                    check(SystemClock.elapsedRealtime() < deadline) { "Phone did not join test channel" }
                    SystemClock.sleep(50)
                }
                instrumentation.sendStatus(0, Bundle().apply { putString("phone", "ready") })
                for (n in 1..3) {
                    while (!synchronized(bursts) { bursts.values.count { it.size == 250 } >= n }) {
                        check(V5CaptureTrace.droppedEvents() == 0L) { "Invalid consumption callback" }
                        check(SystemClock.elapsedRealtime() < deadline) { "Missing consumed phrase $n" }
                        SystemClock.sleep(50)
                    }
                    instrumentation.sendStatus(0, Bundle().apply { putString("phone", "consumed$n") })
                }
                check(V5CaptureTrace.droppedEvents() == 0L)
                val result = JSONArray()
                synchronized(bursts) {
                    for ((burst, hashes) in bursts) result.put(JSONObject().put("burst", burst)
                        .put("digest", V5CaptureTrace.packetHash(hashes.joinToString("").toByteArray())))
                }
                val transport = JSONArray()
                val snapshot = wire.snapshot()
                check(snapshot.isNull("failure")) { "Incomplete public socket observation" }
                val events = snapshot.getJSONArray("events")
                val members = mutableListOf<String>()
                for (i in 0 until events.length()) {
                    val event = events.getJSONObject(i)
                    if (event.getString("event") != "receive_text") continue
                    val msg = JSONObject(String(Base64.decode(event.getString("base64"), Base64.DEFAULT), Charsets.UTF_8))
                    if (msg.optString("type") == "snapshot") {
                        check(msg.getString("channel") == room)
                        val member = msg.getString("member_id")
                        if (member !in members) members.add(member)
                        transport.put(JSONObject().put("socket", event.getInt("socket"))
                            .put("member", members.indexOf(member)).put("elapsedNs", event.getLong("entered_elapsed_ns")))
                    }
                }
                check(transport.length() > 0)
                instrumentation.sendStatus(0, Bundle().apply {
                    putString("phoneResult", JSONObject().put("bursts", result).put("snapshots", transport).toString())
                })
            }
        }
    } finally {
        context.unbindService(binding)
    }
}
