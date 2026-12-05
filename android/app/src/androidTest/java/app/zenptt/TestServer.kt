// The instrumentation peer speaks v5; fixture policy is independent of production defaults.
package app.zenptt

import androidx.test.platform.app.InstrumentationRegistry
import kotlinx.serialization.json.*

internal fun testServerAddress(): String {
    val context = InstrumentationRegistry.getInstrumentation().context
    val policy = context.assets.open("policy.json").bufferedReader().use { Json.parseToJsonElement(it.readText()).jsonObject }
    check(policy.keys == setOf("audio_lifetime_ms", "group_frames", "initial_lease_ms", "active_lease_ms", "max_burst_ms", "resume_window_ms"))
    check(policy.getValue("audio_lifetime_ms").jsonPrimitive.long == 5000L)
    check(ZenWebSocketClient.WEBSOCKET_SUBPROTOCOL == "zenptt.v5")
    return InstrumentationRegistry.getArguments().getString("serverAddress") ?: "ws://10.0.2.2:8080"
}
