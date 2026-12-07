// Hosts Compose and bridges permissions, service binding, APK installation, and diagnostic sharing.
// The foreground service owns the active session across Activity recreation.
package app.zenptt

import app.zenptt.headset.*

import android.Manifest
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.ServiceConnection
import android.content.pm.PackageManager
import android.content.pm.PackageInfo
import android.os.Bundle
import android.os.IBinder
import android.os.PowerManager
import android.net.Uri
import android.provider.Settings
import android.view.KeyEvent
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.lifecycleScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.File

internal fun shouldAutoConnect(state: ChannelUiState, explicitlyDisconnected: Boolean): Boolean =
    !explicitlyDisconnected && state.currentChannel == null && state.channelCode.isNotBlank()

internal fun shouldConnectAfterFrequencySubmit(
    state: ChannelUiState,
    normalizedFrequency: String?,
): Boolean = state.currentChannel == null &&
    normalizedFrequency != null &&
    normalizedFrequency != state.channelCode

internal enum class AccessiblePttAction { Start, Stop, Disabled }

internal fun accessiblePttAction(state: ChannelUiState): AccessiblePttAction = when {
    state.pendingPtt -> AccessiblePttAction.Stop
    state.status == SessionStatus.PlayingEcho && state.playbackInterruptible ->
        AccessiblePttAction.Start
    state.status == SessionStatus.Ready ||
        state.status == SessionStatus.Receiving ||
        state.currentChannel == null ||
        state.status == SessionStatus.Connecting ||
        state.status == SessionStatus.Reconnecting ||
        state.status == SessionStatus.ConnectionError -> AccessiblePttAction.Start
    state.status == SessionStatus.Requesting ||
        state.status == SessionStatus.Transmitting ||
        state.status == SessionStatus.Busy -> AccessiblePttAction.Stop
    else -> AccessiblePttAction.Disabled
}

internal fun shouldReleaseAccessiblePtt(state: ChannelUiState): Boolean = when {
    state.pendingPtt -> false
    else -> state.currentChannel == null || state.status in setOf(
        SessionStatus.Connecting,
        SessionStatus.Reconnecting,
        SessionStatus.ConnectionError,
        SessionStatus.Releasing,
        SessionStatus.PlayingEcho,
    )
}

class MainActivity : ComponentActivity() {
    private val uiState = MutableStateFlow(ChannelUiState())
    private val hardwareStatus = MutableStateFlow("")
    private val pttSetup = MutableStateFlow<HeadsetSetupState?>(null)
    private var pttSetupJob: Job? = null
    private val audioRouteStatus = MutableStateFlow(AudioRouteStatus.Inactive)
    private val batteryOptimizationWarning = MutableStateFlow(false)
    internal val appUpdateCoordinator by lazy {
        AppUpdateCoordinator(appUpdateClient, File(cacheDir, "updates"))
    }
    private val appUpdateClient: AppUpdateClient = OkHttpAppUpdateClient()
    private var service: PttForegroundService? = null
    private var diagnosticsState by mutableStateOf<StateFlow<DiagnosticsUiState>?>(null)
    private var stateJob: Job? = null
    private var hardwareJob: Job? = null
    private var audioRouteJob: Job? = null
    private var bound = false
    private var pendingEcho: Boolean? = null
    private var autoConnectAttempted = false
    private var explicitlyDisconnected = false
    private var accessibilityPttLatched = false
    private var localUiErrorId = 0

    private val serviceConnection = object : ServiceConnection {
        override fun onServiceConnected(name: ComponentName, binder: IBinder) {
            val connectedService = (binder as PttForegroundService.LocalBinder).service
            service = connectedService
            diagnosticsState = connectedService.diagnosticsState
            connectedService.cancelPttSetup()
            pttSetupJob?.cancel()
            pttSetupJob = lifecycleScope.launch {
                connectedService.pttSetup.collect { pttSetup.value = it }
            }
            stateJob?.cancel()
            hardwareJob?.cancel()
            audioRouteJob?.cancel()
            stateJob = lifecycleScope.launch {
                connectedService.state.collect { next ->
                    uiState.value = next
                    if (accessibilityPttLatched && shouldReleaseAccessiblePtt(next)) {
                        releaseAccessibilityPtt()
                    }
                }
            }
            hardwareJob = lifecycleScope.launch {
                connectedService.hardwareStatus.collect { hardwareStatus.value = it }
            }
            audioRouteJob = lifecycleScope.launch {
                connectedService.audioRouteStatus.collect { audioRouteStatus.value = it }
            }
            if (!autoConnectAttempted) {
                autoConnectAttempted = true
                val initialState = connectedService.state.value
                if (shouldAutoConnect(initialState, explicitlyDisconnected)) {
                    requestSessionStart(echo = false, source = "automatic")
                }
            }
        }

        override fun onServiceDisconnected(name: ComponentName) {
            pttSetupJob?.cancel()
            pttSetup.value = null
            stateJob?.cancel()
            hardwareJob?.cancel()
            audioRouteJob?.cancel()
            service = null
            diagnosticsState = null
            accessibilityPttLatched = false
            uiState.value = uiState.value.copy(
                currentChannel = null,
                status = SessionStatus.ConnectionError,
                uiError = UiError(
                    id = ++localUiErrorId,
                    target = UiErrorTarget.General,
                    message = "Background service stopped unexpectedly.",
                ),
            )
        }
    }

    private val sessionPermissions = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions(),
    ) { permissions ->
        service?.permissionChanged()
        service?.recordDiagnostic("permission_result", mapOf("result" to if (hasRequiredPermissions()) "granted" else "denied"))
        permissions.forEach { (permission, granted) ->
            val reason = when (permission) {
                Manifest.permission.RECORD_AUDIO -> "microphone"
                Manifest.permission.BLUETOOTH_CONNECT -> "nearby_devices"
                Manifest.permission.POST_NOTIFICATIONS -> "notifications"
                Manifest.permission.ACCESS_LOCAL_NETWORK -> "local_network"
                else -> return@forEach
            }
            service?.recordDiagnostic("ux", mapOf("action" to "permission", "reason" to reason,
                "result" to if (granted) "granted" else "denied"))
        }
        val echo = pendingEcho ?: return@registerForActivityResult
        pendingEcho = null
        if (hasRequiredPermissions()) {
            startSession(echo)
        } else {
            service?.connectionAttemptFailed("permission")
            reportError(
                "Allow microphone and notifications, plus nearby permissions required by your server or headset.",
            )
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        appUpdateClient.setDiagnosticListener { service?.recordDiagnostic("error", mapOf("reason" to "settings")) }
        enableEdgeToEdge(
            statusBarStyle = SystemBarStyle.light(
                android.graphics.Color.WHITE,
                android.graphics.Color.WHITE,
            ),
            navigationBarStyle = SystemBarStyle.light(
                android.graphics.Color.WHITE,
                android.graphics.Color.WHITE,
            ),
        )
        explicitlyDisconnected = savedInstanceState?.getBoolean(EXPLICIT_DISCONNECT_KEY) == true
        val store = SharedPreferencesConnectionPreferences(this)
        uiState.value = store.loadInitialChannelState()
        setContent {
            val state by uiState.collectAsStateWithLifecycle()
            val headsetStatus by hardwareStatus.collectAsStateWithLifecycle()
            val setupState by pttSetup.collectAsStateWithLifecycle()
            val showBatteryWarning by batteryOptimizationWarning.collectAsStateWithLifecycle()
            val updateState by appUpdateCoordinator.state.collectAsStateWithLifecycle()
            ZenPttApp(
                state = state,
                diagnosticsState = diagnosticsState,
                hardwareStatus = headsetStatus,
                pttSetup = setupState,
                showBatteryOptimizationWarning = showBatteryWarning,
                appUpdateState = updateState,
                appUpdateActions = AppUpdateActions(
                    check = ::checkForUpdates,
                    downloadAndInstall = ::downloadAndInstallUpdate,
                ),
                actions = ChannelActions(
                    submitFrequency = { submitFrequency(it, "keyboard") },
                    submitHistory = { submitFrequency(it, "history") },
                    frequencyDraftChanged = { value -> service?.setChannelCode(value) },
                    toggleConnection = ::toggleConnection,
                    pttDown = ::pttDown,
                    pttUp = { service?.pttUp() },
                    toggleAccessiblePtt = ::toggleAccessiblePtt,
                    releaseAccessiblePtt = ::releaseAccessibilityPtt,
                    applySettings = ::applySettings,
                    serverDraftChanged = ::serverDraftChanged,
                    setHeadsetSettings = ::setHeadsetSettings,
                    beginPttSetup = {
                        requestPttBluetoothPermission()
                        service?.beginPttSetup(useProtocolHints = !intent.getBooleanExtra("headset_disable_protocol_hints", false))
                    },
                    selectHeadsetDevice = { service?.selectHeadsetDevice(it) },
                    confirmHeadsetTest = { service?.confirmHeadsetTest(it) },
                    cancelPttSetup = { service?.cancelPttSetup() },
                    nextSetupStep = { service?.nextSetupStep() },
                    retryPttSetup = { service?.retryPttSetup() },
                    choosePttBehavior = { service?.choosePttBehavior(it) },
                    savePttSetup = { service?.savePttSetup() },
                    consumeUiError = ::consumeUiError,
                    consumePttNotice = ::consumePttNotice,
                    pingServer = { address -> service?.pingServer(address) },
                    openBatteryOptimizationSettings = ::openBatteryOptimizationSettings,
                ),
            )
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        outState.putBoolean(EXPLICIT_DISCONNECT_KEY, explicitlyDisconnected)
        super.onSaveInstanceState(outState)
    }

    override fun onStart() {
        super.onStart()
        bound = bindService(
            Intent(this, PttForegroundService::class.java),
            serviceConnection,
            Context.BIND_AUTO_CREATE,
        )
    }

    override fun onResume() {
        super.onResume()
        val powerManager = getSystemService(PowerManager::class.java)
        batteryOptimizationWarning.value =
            !powerManager.isIgnoringBatteryOptimizations(packageName)
    }

    override fun onStop() {
        service?.cancelPttSetup()
        pttSetupJob?.cancel()
        pttSetup.value = null
        releaseAccessibilityPtt()
        stateJob?.cancel()
        hardwareJob?.cancel()
        audioRouteJob?.cancel()
        if (bound) {
            unbindService(serviceConnection)
            bound = false
        }
        service = null
        super.onStop()
    }

    override fun onKeyDown(keyCode: Int, event: KeyEvent): Boolean {
        if (service?.handleKeyEvent(event) == true) return true
        return super.onKeyDown(keyCode, event)
    }

    override fun onKeyUp(keyCode: Int, event: KeyEvent): Boolean {
        if (service?.handleKeyEvent(event) == true) return true
        return super.onKeyUp(keyCode, event)
    }

    private fun pttDown() {
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) ==
            PackageManager.PERMISSION_GRANTED
        ) {
            service?.pttDown()
        } else {
            service?.pttPermissionDenied("screen")
            service?.playPttRejected(
                "Allow microphone access, then release and press PTT again.",
            ) ?: reportError("Allow microphone access before using PTT.")
            sessionPermissions.launch(arrayOf(Manifest.permission.RECORD_AUDIO))
        }
    }

    private fun toggleConnection() {
        val connectedService = service
        if (connectedService == null) {
            reportError("Background service is not ready. Try again.")
            return
        }
        val snapshot = connectedService.state.value
        when {
            snapshot.currentChannel == null -> {
                explicitlyDisconnected = false
                requestSessionStart(echo = false)
            }
            snapshot.status == SessionStatus.ConnectionError -> {
                connectedService.beginConnectionAttempt("screen")
                connectedService.reconnect()
            }
            else -> {
                releaseAccessibilityPtt()
                explicitlyDisconnected = true
                PttForegroundService.disconnect(this)
            }
        }
    }

    private fun submitFrequency(value: String, source: String): Boolean {
        val connectedService = service
        if (connectedService == null) {
            reportError("Background service is not ready. Try again.")
            return false
        }
        val snapshot = connectedService.state.value
        val normalized = InputValidator.channelCode(value)
        val channelChanged = normalized != null && normalized != snapshot.channelCode
        val shouldConnect = shouldConnectAfterFrequencySubmit(snapshot, normalized)
        if (normalized == null || channelChanged && (shouldConnect || snapshot.currentChannel != null)) {
            connectedService.beginConnectionAttempt(source)
        }
        if (!connectedService.applyChannelCode(value)) {
            connectedService.connectionAttemptFailed("invalid_channel")
            return false
        }
        if (channelChanged) {
            explicitlyDisconnected = false
            if (shouldConnect) requestSessionStart(echo = false, source = null)
        }
        return true
    }

    private fun toggleAccessiblePtt() {
        val connectedService = service ?: return
        when (accessiblePttAction(connectedService.state.value)) {
            AccessiblePttAction.Start -> {
                if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) !=
                    PackageManager.PERMISSION_GRANTED
                ) {
                    service?.pttPermissionDenied("accessibility")
                    service?.playPttRejected(
                        "Allow microphone access, then release and press PTT again.",
                    ) ?: reportError("Allow microphone access before using PTT.")
                    sessionPermissions.launch(arrayOf(Manifest.permission.RECORD_AUDIO))
                    return
                }
                accessibilityPttLatched = true
                connectedService.accessibilityPttDown()
                val next = connectedService.state.value
                val announcement = if (next.status == SessionStatus.Busy) {
                    next.pttNotice?.message ?: "PTT unavailable. Double-tap to release, then try again."
                } else {
                    "PTT engaged, double-tap to finish"
                }
                window.decorView.announceForAccessibility(announcement)
            }
            AccessiblePttAction.Stop -> if (releaseAccessibilityPtt()) {
                window.decorView.announceForAccessibility("Transmission finished")
            }
            AccessiblePttAction.Disabled -> Unit
        }
    }

    private fun releaseAccessibilityPtt(): Boolean {
        if (!accessibilityPttLatched) return false
        accessibilityPttLatched = false
        service?.accessibilityPttUp()
        return true
    }

    private fun serverDraftChanged() {
        service?.invalidateServerCheck()
        appUpdateCoordinator.addressChanged()
    }

    private fun setHeadsetSettings(value: HeadsetSettings) {
        val connectedService = service
        if (connectedService != null) {
            connectedService.setHeadsetSettings(value)
        } else {
            reportError("Background service is not ready. Try again.")
            return
        }
        if (value.enabled) requestPttBluetoothPermission()
    }

    private fun requestPttBluetoothPermission() {
        val permissions = buildList {
            add(Manifest.permission.BLUETOOTH_CONNECT)
        }.filter { ContextCompat.checkSelfPermission(this, it) != PackageManager.PERMISSION_GRANTED }
        if (permissions.isNotEmpty()) sessionPermissions.launch(permissions.toTypedArray())
    }

    private fun consumeUiError(id: Int) {
        service?.consumeUiError(id)
        if (uiState.value.uiError?.id == id) {
            uiState.value = uiState.value.copy(uiError = null)
        }
    }

    private fun applySettings(
        serverAddress: String,
        powerSaveTimeoutMinutes: String,
    ): Boolean {
        val connectedService = service
        if (connectedService == null) {
            reportError("Background service is not ready. Try again.")
            return false
        }
        val previousAddress = connectedService.state.value.serverAddress
        val applied = connectedService.applySettings(
            serverAddress,
            powerSaveTimeoutMinutes,
        )
        if (applied && previousAddress != connectedService.state.value.serverAddress) {
            appUpdateCoordinator.addressChanged()
        }
        return applied
    }

    private fun requestSessionStart(echo: Boolean, source: String? = "screen") {
        val connectedService = service
        if (connectedService == null) {
            reportError("Background service is not ready. Try again.")
            return
        }
        source?.let(connectedService::beginConnectionAttempt)
        if (!connectedService.prepareConnection(echo)) {
            connectedService.connectionAttemptFailed("invalid_settings")
            return
        }
        if (hasRequiredPermissions()) {
            startSession(echo)
            return
        }
        pendingEcho = echo
        sessionPermissions.launch(requiredPermissions())
    }

    private fun startSession(echo: Boolean) {
        val state = service?.state?.value ?: return
        runCatching { PttForegroundService.connect(this, state, echo) }
            .onFailure {
                service?.connectionAttemptFailed("failed_to_start")
                reportError(
                    "Unable to start background mode. Try again while the app is open.",
                )
            }
    }

    private fun reportError(
        message: String,
        target: UiErrorTarget = UiErrorTarget.General,
    ) {
        service?.reportError(target, message)
            ?: run {
                uiState.value = uiState.value.copy(
                    uiError = UiError(++localUiErrorId, target, message),
                )
            }
    }

    private fun hasRequiredPermissions(): Boolean = requiredPermissions().all {
        ContextCompat.checkSelfPermission(this, it) == PackageManager.PERMISSION_GRANTED
    }

    private fun requiredPermissions(): Array<String> = buildList {
        add(Manifest.permission.RECORD_AUDIO)
        if (uiState.value.headsetSettings.enabled) add(Manifest.permission.BLUETOOTH_CONNECT)
        add(Manifest.permission.POST_NOTIFICATIONS)
        if (InputValidator.isLocalServerAddress(uiState.value.serverAddress)) {
            add(Manifest.permission.ACCESS_LOCAL_NETWORK)
        }
    }.toTypedArray()

    private fun checkForUpdates(value: String) {
        val address = validatedUpdateAddress(value) ?: return
        appUpdateCoordinator.check(address, installedVersionCode(), appVersion())
    }

    private fun consumePttNotice(id: Int) {
        service?.consumePttNotice(id)
        if (uiState.value.pttNotice?.id == id) {
            uiState.value = uiState.value.copy(pttNotice = null)
        }
    }

    private fun downloadAndInstallUpdate(value: String) {
        if (appUpdateCoordinator.state.value.available == null) return
        if (!ensureInstallPermission()) return
        val address = validatedUpdateAddress(value) ?: return
        appUpdateCoordinator.downloadAndVerify(address) { downloaded ->
            lifecycleScope.launch {
                val expected = withContext(Dispatchers.IO) { isExpectedUpdate(downloaded) }
                if (!appUpdateCoordinator.isCurrentUpdate(downloaded)) return@launch
                if (expected) openUpdateInstaller(downloaded.file)
                else appUpdateCoordinator.showStatus("Downloaded update could not be verified")
            }
        }
    }

    internal fun ensureInstallPermission(
        canInstall: Boolean = packageManager.canRequestPackageInstalls(),
        launch: (Intent) -> Unit = { startActivity(it) },
    ): Boolean {
        if (!canInstall) {
            appUpdateCoordinator.showStatus(
                "Allow ZenPTT to install apps, then tap Install again",
            )
            launch(
                Intent(
                    Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                    Uri.parse("package:$packageName"),
                ),
            )
            return false
        }
        return true
    }

    private fun validatedUpdateAddress(value: String): String? {
        val address = InputValidator.serverAddress(value)
        if (address == null) {
            appUpdateCoordinator.addressChanged()
            appUpdateCoordinator.showStatus("Enter a valid server address")
        }
        return address
    }

    internal fun isExpectedUpdate(update: DownloadedUpdate): Boolean {
        val flags = PackageManager.PackageInfoFlags.of(PackageManager.GET_SIGNING_CERTIFICATES.toLong())
        return runCatching {
            val installed = packageManager.getPackageInfo(packageName, flags)
            val archive = packageManager.getPackageArchiveInfo(update.file.absolutePath, flags)
            archive?.matchesUpdate(installed, update.release) == true
        }.getOrDefault(false)
    }

    private fun openUpdateInstaller(file: File) {
        runCatching { startActivity(updateInstallerIntent(file)) }.onFailure {
            appUpdateCoordinator.showStatus("Unable to open Android installer")
        }
    }

    internal fun updateInstallerIntent(file: File): Intent {
        val uri = FileProvider.getUriForFile(this, "$packageName.fileprovider", file)
        return Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(uri, "application/vnd.android.package-archive")
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        }
    }

    private fun installedVersionCode(): Long =
        packageManager.getPackageInfo(packageName, 0).longVersionCode

    private fun openBatteryOptimizationSettings() {
        startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
    }

    @Suppress("DEPRECATION")
    private fun appVersion(): String =
        packageManager.getPackageInfo(packageName, 0).versionName ?: "unknown"

    private companion object {
        const val EXPLICIT_DISCONNECT_KEY = "explicit_disconnect"
    }
}

internal fun PackageInfo.matchesUpdate(installed: PackageInfo, release: AppReleaseInfo): Boolean {
    val installedSigners = installed.signingInfo?.apkContentsSigners?.toSet().orEmpty()
    return packageName == installed.packageName &&
        versionName == release.versionName &&
        longVersionCode == release.versionCode &&
        longVersionCode > installed.longVersionCode &&
        installedSigners.isNotEmpty() &&
        signingInfo?.apkContentsSigners?.toSet() == installedSigners
}
