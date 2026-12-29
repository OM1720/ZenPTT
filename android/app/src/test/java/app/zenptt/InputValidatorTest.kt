// Checks server URL conversion, channel normalization, and power-save input limits.
package app.zenptt

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class InputValidatorTest {
    @Test
    fun identifiesLocalServerAddressesForTheAndroidPermissionPrompt() {
        listOf("wss://10.0.2.2:8080", "wss://[fd00::1]", "wss://radio.local", "wss://localhost")
            .forEach { assertTrue(it, InputValidator.isLocalServerAddress(it)) }
        listOf("wss://example.test", "wss://8.8.8.8", "wss://[2001:4860::8888]")
            .forEach { assertFalse(it, InputValidator.isLocalServerAddress(it)) }
    }

    @Test
    fun convertsWebSocketServerAddressToHttp() {
        assertEquals("http://example.test:8080/health", serverHttpUrl("ws://example.test:8080", "/health"))
        assertEquals("https://example.test/diagnostics", serverHttpUrl("wss://example.test/", "/diagnostics"))
    }

    @Test
    fun validatesServerAddress() {
        listOf(
            "wss://example.test:443",
            "wss://example.test:1",
            "wss://example.test:65535",
            "wss://example.test/",
        ).forEach { address ->
            assertEquals(address, InputValidator.serverAddress(address))
        }

        listOf(
            "http://example.test:8000",
            "ftp://example.test",
            "wss://user@example.test",
            "wss://example.test/path",
            "wss://example.test?query=1",
            "wss://example.test#fragment",
            "wss://example.test:0",
            "wss://example.test:65536",
            "wss:///",
        ).forEach { address ->
            assertNull(address, InputValidator.serverAddress(address))
        }
    }

    @Test
    fun allowsPlainWebSocketOnlyInDebug() {
        val address = "ws://10.0.2.2:8080"
        assertEquals(address.takeIf { BuildConfig.DEBUG }, InputValidator.serverAddress(address))
    }

    @Test
    fun normalizesAndValidatesChannelCode() {
        assertEquals("ROOM42", InputValidator.channelCode("room42"))
        assertEquals("446.00625", InputValidator.channelCode("446.00625"))
        assertEquals("ROOM.1", InputValidator.channelCode("room.1"))
        assertEquals("A.B.C", InputValidator.channelCode("a.b.c"))
        listOf("", ".", "...", ".ROOM", "ROOM.", "ROOM..1", "room-42", "room 42", "room,42")
            .forEach { value -> assertNull(value, InputValidator.channelCode(value)) }
        assertNull(InputValidator.channelCode("A".repeat(257)))
    }

    @Test
    fun validatesPowerSaveTimeoutMinutes() {
        assertEquals(1, InputValidator.powerSaveTimeoutMinutes("1"))
        assertEquals(1_440, InputValidator.powerSaveTimeoutMinutes("1440"))
        listOf("", "ten", "0", "1441").forEach { value ->
            assertNull(value, InputValidator.powerSaveTimeoutMinutes(value))
        }
    }

}

