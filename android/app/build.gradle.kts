// Configures the Android application, native codec, dependencies, and test packaging.
// Reads the default host and optional signing identity from ignored local configuration.
import com.android.build.api.variant.HostTestBuilder
import java.util.Properties
import javax.inject.Inject
import org.gradle.api.file.FileSystemOperations
import org.jetbrains.kotlin.gradle.dsl.JvmTarget

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.plugin.compose")
    id("org.jetbrains.kotlin.plugin.serialization")
}

val androidApi = providers.gradleProperty("zenptt.android.api").get().toInt()
val serverEnvironmentFile = rootProject.file("../private/secrets/server.env")
require(serverEnvironmentFile.isFile) {
    "Copy server.env.example to private/secrets/server.env and set ZENPTT_DOMAIN"
}
val serverEnvironment = serverEnvironmentFile.readLines()
val serverDomain = serverEnvironment.firstOrNull()
    ?.takeIf { it.startsWith("ZENPTT_DOMAIN=") }
    ?.substringAfter('=')
require(!serverDomain.isNullOrBlank() && serverDomain.matches(Regex("^[A-Za-z0-9.-]+$"))) {
    "The first server.env line must contain a valid ZENPTT_DOMAIN"
}
val signingFile = rootProject.file("../private/secrets/android/signing.properties")
val signingProperties = Properties()
if (signingFile.isFile) {
    signingFile.inputStream().use(signingProperties::load)
    for (name in listOf("storeFile", "storePassword", "keyAlias", "keyPassword")) {
        require(!signingProperties.getProperty(name).isNullOrBlank()) {
            "private/secrets/android/signing.properties must define $name"
        }
    }
    require(rootProject.file(signingProperties.getProperty("storeFile")).isFile) {
        "The signing key named by private/secrets/android/signing.properties does not exist"
    }
}

android {
    namespace = "app.zenptt"
    compileSdk { version = release(androidApi) }
    buildToolsVersion = "37.0.0"

    defaultConfig {
        applicationId = "app.zenptt"
        minSdk = androidApi
        targetSdk = androidApi
        versionCode = 26048
        versionName = "0.1.1"
        buildConfigField("String", "DEFAULT_SERVER_ADDRESS", "\"wss://$serverDomain\"")
        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
        ndk {
            abiFilters += listOf("arm64-v8a", "armeabi-v7a", "x86_64")
        }
        externalNativeBuild {
            cmake {
                cppFlags += "-std=c++17"
                arguments += "-DANDROID_SUPPORT_FLEXIBLE_PAGE_SIZES=ON"
            }
        }
    }

    if (signingFile.isFile) signingConfigs {
        getByName("debug") {
            storeFile = rootProject.file(signingProperties.getProperty("storeFile"))
            storePassword = signingProperties.getProperty("storePassword")
            keyAlias = signingProperties.getProperty("keyAlias")
            keyPassword = signingProperties.getProperty("keyPassword")
        }
    }
    if (signingFile.isFile) buildTypes {
        getByName("release").signingConfig = signingConfigs.getByName("debug")
    }

    buildFeatures {
        buildConfig = true
        compose = true
    }

    ndkVersion = "27.0.12077973"
    externalNativeBuild {
        cmake {
            path = file("src/main/cpp/CMakeLists.txt")
            version = "3.22.1"
        }
    }

    packaging {
        dex.useLegacyPackaging = true
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

kotlin { compilerOptions { jvmTarget.set(JvmTarget.JVM_17) } }

abstract class CopyV5Fixtures : DefaultTask() {
    @get:InputFiles
    @get:PathSensitive(PathSensitivity.NAME_ONLY)
    abstract val fixtures: ConfigurableFileCollection
    @get:OutputDirectory abstract val fixtureDirectory: DirectoryProperty
    @get:Inject abstract val fileOperations: FileSystemOperations

    @TaskAction
    fun copyFixtures() {
        fileOperations.sync {
            from(fixtures)
            into(fixtureDirectory)
        }
    }
}

val protocolFixtures = rootProject.file("../tests/protocol_v5")
val instrumentedFixtures = listOf("policy.json", "controls.json", "binary.json", "traces.json")
androidComponents.onVariants { variant ->
    if (variant.buildType == "debug") {
        variant.outputs.forEach { it.versionCode.set(26046) }
    }
    val suffix = variant.name.replaceFirstChar { it.uppercaseChar() }
    variant.hostTests[HostTestBuilder.UNIT_TEST_TYPE]?.sources?.resources?.addGeneratedSourceDirectory(
        tasks.register<CopyV5Fixtures>("copy${suffix}UnitTestV5Fixtures") {
            fixtures.from((instrumentedFixtures + "binary_boundaries.json").map(protocolFixtures::resolve))
        },
        CopyV5Fixtures::fixtureDirectory,
    )
    variant.androidTest?.sources?.assets?.addGeneratedSourceDirectory(
        tasks.register<CopyV5Fixtures>("copy${suffix}AndroidTestV5Fixtures") {
            fixtures.from(instrumentedFixtures.map(protocolFixtures::resolve))
        },
        CopyV5Fixtures::fixtureDirectory,
    )
}

configurations.configureEach {
    exclude(group = "androidx.compose.material", module = "material-icons-core")
}

dependencies {
    implementation(project(":headset"))
    val composeBom = platform("androidx.compose:compose-bom:2024.12.01")
    implementation(composeBom)
    androidTestImplementation(composeBom)
    implementation("androidx.activity:activity-compose:1.10.0")
    implementation("androidx.compose.material3:material3")
    implementation("androidx.compose.ui:ui")
    implementation("androidx.lifecycle:lifecycle-runtime-compose:2.8.7")
    implementation("com.squareup.okhttp3:okhttp:4.12.1")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.9.0")
    implementation("org.jetbrains.kotlinx:kotlinx-serialization-json:1.7.3")
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.jetbrains.kotlinx:kotlinx-coroutines-test:1.9.0")
    androidTestImplementation("androidx.test.ext:junit:1.2.1")
    // Android 17 removed the reflective InputManager singleton used by older Espresso builds.
    androidTestImplementation("androidx.test.espresso:espresso-core:3.8.0-alpha04")
    androidTestImplementation("androidx.compose.ui:ui-test-junit4")
    debugImplementation("androidx.compose.ui:ui-test-manifest")
}
