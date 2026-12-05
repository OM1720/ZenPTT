// Run first with microphone and Bluetooth access revoked by the instrumentation gate.
package app.zenptt

import android.Manifest
import android.accessibilityservice.AccessibilityServiceInfo
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.ServiceConnection
import android.content.pm.PackageManager
import android.os.IBinder
import android.view.accessibility.AccessibilityNodeInfo
import androidx.compose.ui.test.junit4.createEmptyComposeRule
import androidx.compose.ui.test.ComposeTimeoutException
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.performTextReplacement
import androidx.compose.ui.test.performTouchInput
import androidx.core.content.ContextCompat
import androidx.test.core.app.ActivityScenario
import androidx.test.platform.app.InstrumentationRegistry
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import org.json.JSONArray
import org.json.JSONObject

class MicrophonePermissionFlowTest {
    @get:Rule val compose = createEmptyComposeRule()

    @Test
    fun microphoneDenialNeedsANewPressAfterPermissionGrant() {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        val context = instrumentation.targetContext
        val permissionRecords = JSONArray()
        fun retainPermission(event: String, service: PttForegroundService? = null) {
            val state = service?.state?.value
            permissionRecords.put(JSONObject().put("event", event)
                .put("microphone", ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO))
                .put("bluetooth", ContextCompat.checkSelfPermission(context, Manifest.permission.BLUETOOTH_CONNECT))
                .put("channel", state?.currentChannel ?: JSONObject.NULL)
                .put("status", state?.status?.toString() ?: JSONObject.NULL))
        }
        retainPermission("revoked")
        assertEquals("Gate must revoke microphone permission before this isolated run",
            PackageManager.PERMISSION_DENIED,
            ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO))
        assertEquals("Phone-mode PTT must work without Bluetooth permission",
            PackageManager.PERMISSION_DENIED,
            ContextCompat.checkSelfPermission(context, Manifest.permission.BLUETOOTH_CONNECT))
        instrumentation.uiAutomation.grantRuntimePermission(context.packageName, Manifest.permission.POST_NOTIFICATIONS)
        instrumentation.uiAutomation.grantRuntimePermission(context.packageName, Manifest.permission.ACCESS_LOCAL_NETWORK)
        val preferences = context.getSharedPreferences("zenptt", Context.MODE_PRIVATE)
        val saved = preferences.all.toMap()
        assertTrue(preferences.edit().clear().putString("server_address", testServerAddress())
            .putString("last_channel", ECHO_CHANNEL).commit())
        var service: PttForegroundService? = null
        val bound = CountDownLatch(1)
        val connection = object : ServiceConnection {
            override fun onServiceConnected(name: ComponentName, binder: IBinder) {
                service = (binder as PttForegroundService.LocalBinder).service
                bound.countDown()
            }
            override fun onServiceDisconnected(name: ComponentName) = Unit
        }
        assertTrue(context.bindService(Intent(context, PttForegroundService::class.java), connection, Context.BIND_AUTO_CREATE))
        try {
            assertTrue(bound.await(10, TimeUnit.SECONDS))
            ActivityScenario.launch(MainActivity::class.java).use {
                // The Activity's initial connection asks for the missing microphone permission.
                clickPermission("permission_deny_button")
                retainPermission("denied", service)
                compose.runOnIdle {
                    assertNull(service!!.state.value.currentChannel)
                    assertNotEquals(SessionStatus.Transmitting, service!!.state.value.status)
                }
                compose.onNodeWithTag("frequency").performTextReplacement("PERMISSION")
                val ptt = compose.onNodeWithTag("ptt")
                ptt.performTouchInput { down(center) }
                clickPermission("permission_allow_foreground_only_button")
                ptt.performTouchInput { up() }
                compose.waitUntil(10_000) {
                    ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED
                }
                compose.runOnIdle {
                    assertNull("Grant must not replay the earlier press", service!!.state.value.currentChannel)
                    assertNotEquals(SessionStatus.Transmitting, service!!.state.value.status)
                }
                retainPermission("granted_without_replay", service)
                val previousErrorId = service!!.state.value.uiError?.id
                val observedStates = mutableListOf<String>()
                var previousDescription: String? = null
                fun observePress(): ChannelUiState {
                    val snapshot = service!!.state.value
                    val description = "state=${snapshot.status}, channel=${snapshot.currentChannel}, " +
                        "participants=${snapshot.participantCount}, pending=${snapshot.pendingPtt}, " +
                        "connection=${snapshot.connectionDetail}, error=${snapshot.uiError?.message}, " +
                        "pttError=${snapshot.pttError}, notice=${snapshot.pttNotice?.message}"
                    if (description != previousDescription) {
                        if (observedStates.size == 16) observedStates.removeAt(0)
                        observedStates += description
                        previousDescription = description
                    }
                    return snapshot
                }
                observePress()
                retainPermission("fresh_press", service)
                ptt.performTouchInput { down(center) }
                val observed = try {
                    compose.waitUntil(10_000) {
                        val snapshot = observePress()
                        snapshot.status == SessionStatus.Transmitting ||
                            snapshot.uiError?.id?.let { it != previousErrorId } == true
                    }
                    true
                } catch (_: ComposeTimeoutException) {
                    false
                }
                val afterPress = observePress()
                // Capture before Activity cleanup; observations are sampled, not a complete event trace.
                val pressDetails = "PTT observations before cleanup:\n" + observedStates.joinToString("\n")
                assertTrue(pressDetails, observed)
                assertEquals(pressDetails, SessionStatus.Transmitting, afterPress.status)
                assertEquals("PERMISSION", service!!.state.value.currentChannel)
                retainPermission("transmitting", service)
                ptt.performTouchInput { up() }
                compose.waitUntil(10_000) { service!!.state.value.status == SessionStatus.Ready }
                retainPermission("released", service)
            }
        } finally {
            PttForegroundService.disconnect(context)
            context.unbindService(connection)
            context.stopService(Intent(context, PttForegroundService::class.java))
            val editor = preferences.edit().clear()
            for ((key, value) in saved) when (value) {
                is String -> editor.putString(key, value)
                is Int -> editor.putInt(key, value)
                is Long -> editor.putLong(key, value)
                is Float -> editor.putFloat(key, value)
                is Boolean -> editor.putBoolean(key, value)
                is Set<*> -> editor.putStringSet(key, value.filterIsInstance<String>().toSet())
            }
            assertTrue(editor.commit())
            retainNativeAndroid("PERMISSION", JSONObject().put("case", "microphoneDenialNeedsANewPressAfterPermissionGrant")
                .put("records", permissionRecords))
        }
    }

    private fun clickPermission(id: String) {
        val automation = InstrumentationRegistry.getInstrumentation().uiAutomation
        automation.serviceInfo = automation.serviceInfo.apply {
            flags = flags or AccessibilityServiceInfo.FLAG_REPORT_VIEW_IDS
        }
        var button: AccessibilityNodeInfo? = null
        compose.waitUntil(10_000) {
            val root = automation.rootInActiveWindow
            button = sequenceOf("com.android.permissioncontroller", "com.google.android.permissioncontroller")
                .mapNotNull { root?.findAccessibilityNodeInfosByViewId("$it:id/$id")?.firstOrNull() }.firstOrNull()
            button != null
        }
        assertTrue(button!!.performAction(AccessibilityNodeInfo.ACTION_CLICK))
    }
}
