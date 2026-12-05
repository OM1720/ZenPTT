package app.zenptt

import android.media.AudioDeviceInfo
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class CaptureInputRouteTest {
    private val phone = AudioDeviceInfo.TYPE_BUILTIN_MIC
    private val sco = AudioDeviceInfo.TYPE_BLUETOOTH_SCO
    private val ble = AudioDeviceInfo.TYPE_BLE_HEADSET

    @Test fun phoneAcceptsBothTheExpectedPortAndAnotherBuiltInMic() {
        assertTrue(captureInputMatches(phone, phone, sameDevice = true))
        assertTrue(captureInputMatches(phone, phone, sameDevice = false))
    }

    @Test fun phoneRejectsMissingAndExternalInputs() {
        assertFalse(captureInputMatches(phone, null, sameDevice = false))
        assertFalse(captureInputMatches(phone, sco, sameDevice = false))
        assertFalse(captureInputMatches(phone, AudioDeviceInfo.TYPE_USB_HEADSET, sameDevice = true))
    }

    @Test fun bluetoothRequiresTheSelectedInputAndTransport() {
        for (type in listOf(sco, ble)) {
            assertTrue(captureInputMatches(type, type, sameDevice = true))
            assertFalse(captureInputMatches(type, type, sameDevice = false))
            assertFalse(captureInputMatches(type, phone, sameDevice = false))
            assertFalse(captureInputMatches(type, null, sameDevice = false))
        }
        assertFalse(captureInputMatches(sco, ble, sameDevice = true))
    }
}
