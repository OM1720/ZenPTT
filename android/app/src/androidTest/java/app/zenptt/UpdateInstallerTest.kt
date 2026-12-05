// Exercises the Activity's installer bridge without launching an OS installation.
package app.zenptt

import android.content.Intent
import android.content.pm.PackageManager
import android.provider.Settings
import androidx.test.core.app.ActivityScenario
import org.junit.Assert.*
import org.junit.Test
import java.io.File

class UpdateInstallerTest {
    @Test
    fun comparesArchiveIdentityAndVersionWithInstalledPackage() {
        ActivityScenario.launch(MainActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                val pm = activity.packageManager
                val flags = PackageManager.PackageInfoFlags.of(PackageManager.GET_SIGNING_CERTIFICATES.toLong())
                val installed = pm.getPackageInfo(activity.packageName, flags)
                val archive = requireNotNull(pm.getPackageArchiveInfo(activity.applicationInfo.sourceDir, flags))
                val release = AppReleaseInfo(archive.longVersionCode, requireNotNull(archive.versionName), "0".repeat(64), 1)
                assertFalse(archive.matchesUpdate(installed, release))
                installed.setLongVersionCode(release.versionCode - 1)
                assertTrue(archive.matchesUpdate(installed, release))
                assertFalse(archive.matchesUpdate(installed, release.copy(versionCode = release.versionCode + 1)))
                assertFalse(archive.matchesUpdate(installed, release.copy(versionName = "other")))
                archive.packageName = "app.other"
                assertFalse(archive.matchesUpdate(installed, release))
                archive.packageName = installed.packageName
                archive.signingInfo = pm.getPackageInfo("android", flags).signingInfo
                assertFalse(archive.matchesUpdate(installed, release))
            }
        }
    }

    @Test
    fun installerReceivesReadableContentUriAndFailuresReachUiState() {
        ActivityScenario.launch(MainActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                val bytes = "verified update fixture".toByteArray()
                val file = File(activity.cacheDir, "updates/installer-fixture.apk")
                file.parentFile!!.mkdirs()
                file.writeBytes(bytes)
                try {
                    val update = DownloadedUpdate(AppReleaseInfo(1, "fixture", "0".repeat(64), bytes.size.toLong()), file)
                    val intent = activity.updateInstallerIntent(file)
                    assertEquals(Intent.ACTION_VIEW, intent.action)
                    assertEquals("content", intent.data!!.scheme)
                    assertEquals("${activity.packageName}.fileprovider", intent.data!!.authority)
                    assertEquals("application/vnd.android.package-archive", intent.type)
                    assertTrue(intent.flags and Intent.FLAG_GRANT_READ_URI_PERMISSION != 0)
                    activity.contentResolver.openInputStream(intent.data!!)!!.use { assertArrayEquals(bytes, it.readBytes()) }
                    assertFalse(activity.isExpectedUpdate(update))
                    var launched: Intent? = null
                    assertFalse(activity.ensureInstallPermission(false) { launched = it })
                    assertEquals(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, launched!!.action)
                    assertEquals("package:${activity.packageName}", launched!!.data.toString())
                    assertEquals("Allow ZenPTT to install apps, then tap Install again", activity.appUpdateCoordinator.state.value.status)
                } finally { file.delete() }
            }
        }
    }
}
