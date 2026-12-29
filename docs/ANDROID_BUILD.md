# Android build

Status: current

Purpose: build, install, version, and package the current Android client.

Audience: Android developers, testers, and release owners.

Authority: this document owns the supported Android build, signing, versioning,
installation, and APK publication procedure.

Code anchors: `android/app/build.gradle.kts`, `android/signing.properties.example`,
Gradle wrapper files, and `scripts/publish-apk.ps1`.

Update when: SDK/toolchain requirements, variants, permissions, signing, versioning,
publication, or installation changes.

## Requirements

- JDK 17; the Android Studio bundled JBR is supported;
- Android SDK Platform 37.0 and Build Tools 37.0.0;
- NDK 27.0.12077973 and CMake 3.22.1 for the pinned libopus JNI build;
- `ANDROID_HOME` pointing to the SDK for command-line builds;
- a first-line `ZENPTT_DOMAIN` value in `private/secrets/server.env`, copied from
  `server.env.example` and set to the operator's DNS name.

The app uses Android 17 (API 37) as its minimum, compile and target API.
The headset library uses the same minimum and compile API. The values and
the Android test API are defined in `android/gradle.properties`. Gradle 9.6.0
and Android Gradle Plugin 9.5.0 are pinned in the Android project.

## Android Studio

1. Open the `android` directory as the project.
2. Select JDK 17.
3. Install the requested SDK components.
4. Run the `app` debug configuration or `:app:assembleDebug`.

The APK is written to
`android/app/build/outputs/apk/debug/app-debug.apk`.

## Command line

Windows:

```console
cd android
.\gradlew.bat :app:assembleDebug :app:assembleAndroidTest
```

Linux or macOS:

```console
cd android
./gradlew :app:assembleDebug :app:assembleAndroidTest
```

Install with Android platform tools:

```console
adb install -r app/build/outputs/apk/debug/app-debug.apk
```

Use the [Android verification index](../tests/README.md#android) for unit tests, lint, connected instrumentation and server-address overrides.

## Build variants and network policy

The main manifest disables cleartext traffic. `src/debug/AndroidManifest.xml`
enables it only for debug builds so trusted local testing may use `ws://`.
Public clients use `wss://`.

Build the hosted APK with `:app:assembleRelease` and the existing
`private/secrets/android/signing.properties`. Keep the release APK provenance separate from
the debug application and instrumentation pair used by the local test battery.
All three APKs require distinct version codes.

`BuildConfig.DEBUG` makes **Detailed local trace** eligible; collection is still
off until enabled by the Android acceptance observer and resets on service restart. See
[Android trace ownership](ANDROID_CLIENT.md#detailed-local-trace) for private files,
closure markers and collection. Compilation/lint does not package an APK or
establish native acceptance.

`android/app/build.gradle.kts` reads the first `ZENPTT_DOMAIN` line from the
ignored `private/secrets/server.env` and generates the default address as `wss://<domain>`.
The domain must contain only letters, digits, dots, and hyphens. Rebuild the APK
after changing it. Stored packaged-default snapshots allow future default
updates while preserving custom addresses.

## Permissions and foreground service

The manifest declares Internet, local network, wake lock, package installation, microphone,
Bluetooth connection, notifications, and the required foreground-service types.
At session start the activity requires microphone and notification access.
Android 17 requires `ACCESS_LOCAL_NETWORK` to reach a local server. The
activity requests it for private IP addresses and local hostnames. Grant it
in Android settings for a public DNS name that resolves to a local address.
Nearby devices (`BLUETOOTH_CONNECT`) is also required when
the saved headset setting is enabled. Enabling or setting up a headset requests
Bluetooth connection permission separately. The session does not start when a
permission required for that configuration is denied.
The running service adds the connected-device foreground type only after the
headset is enabled and Bluetooth connection permission is granted. It updates
the active type when headset settings or permissions change during a session.

The special package-install permission is requested only through Android system
settings when the user chooses to install an update. The application does not
scan or pair Bluetooth devices.

## Versioning and APK updates

The release `versionCode` and visible `versionName` come from `defaultConfig` in
`android/app/build.gradle.kts`. The debug variant overrides its application version code there.
Increment `versionCode` for every distinct APK. Once published, a version code is
immutable and cannot be reused for different bytes. Keep `versionName` within
the server protocol's release metadata format.

The instrumentation APK has its own `versionCode` in
`android/app/src/androidTest/AndroidManifest.xml`; the full gate requires it to
differ from the application code. Keep the active signer certificate SHA-256,
the starting version floor and the highest allocated code in the ignored
`private/checks/android-identities.json`. Use a single allocator per application
identity and issue every new APK a distinct code above the current high-water mark.

From the repository root, publish the assembled APK and generated metadata with:

```console
.\scripts\publish-apk.ps1
```

Use `-SkipBuild` with an already verified APK for the intended source and
version. To use a separately retained APK, pass `-ApkDirectory` with the
directory that contains it and its matching `output-metadata.json`.
The update client validates metadata, maximum size, final size,
and SHA-256 before Android verifies package signature and version.

## Signing and reproducibility

- Gradle Wrapper fixes the Gradle version.
- Plugin and library versions are fixed in Gradle files.
- Without `private/secrets/android/signing.properties`, a debug build uses the local Android SDK
  debug key. CI does not need a private key.
- For updates, copy `android/signing.properties.example` to the ignored
  `private/secrets/android/signing.properties` and set `storeFile`,
  `storePassword`, `keyAlias`, and `keyPassword`. Keep the keystore in
  `private/secrets/android/` and set `storeFile` to a path relative to the
  project's `android/` directory or to an absolute path.
- A new operator must generate a new keystore and retain it for every update.
  For example, use `keytool -genkeypair -keystore <path> -alias <alias>
  -keyalg RSA -keysize 3072 -validity 10000`, then enter the chosen passwords
  in the local properties file.
- The APK publication script requires explicit signing settings so a missing
  local file cannot silently change an operator's update identity.
- Build directories, caches, downloaded updates, and APK outputs are not committed.

Never delete, replace, or regenerate a keystore used for installed clients.
Android rejects an update signed with a different key; affected devices would
have to uninstall the existing client before installing the replacement, losing
the application's private local data. Before publishing, compare the APK signer
shown by `apksigner verify --print-certs` with the operator's local key record.

The hosting builder copies the already signed APK. Signing keys are never
installed on the server.

For a one-off release build, put signed APKs and their matching metadata in
their retained locations before recording provenance. Keep the requested test
and lint reports there as well. Verify the recorded inputs with
`scripts/build-inputs.py verify-apks` before retiring the isolated Gradle
work directory. The regular local Android battery already removes its build
directory after collecting its results.

### Record APK provenance

Freeze the checkout and private build inputs before Gradle runs. From the
repository root, use a fresh ignored directory under `acceptance/artifacts/`
and the project Python environment. For a signed debug application and
instrumentation pair, run:

~~~powershell
$py = Resolve-Path .venv/Scripts/python.exe
$run = 'acceptance/artifacts/android-build-01'
$settings, $key = & ./scripts/get-signing-inputs.ps1
& $py scripts/build-inputs.py create --root . --output "$run/inputs.json" --local-input private/secrets/server.env --local-input $settings --local-input $key
if ($LASTEXITCODE) { throw 'Could not freeze APK inputs' }
& ./android/gradlew.bat -p android :app:assembleDebug :app:assembleDebugAndroidTest
if ($LASTEXITCODE) { throw 'APK build failed' }
& $py scripts/build-inputs.py record-apks --root . --inputs "$run/inputs.json" --output "$run/android-apks.json" --sdk $env:ANDROID_HOME --application android/app/build/outputs/apk/debug/app-debug.apk --instrumentation android/app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk
if ($LASTEXITCODE) { throw 'APK provenance check failed' }
~~~

Point `apk-provenance` in the local Android settings JSON to that report.
Record release provenance separately with the release variant, its own frozen
inputs and version code, and only the `--application` argument. The recorder
checks the APK signer, application ID, byte hashes and Android inputs before
writing the report. It requires the build tools at `build-tools/35.0.0`
for the release interface shared with the publisher.

## Diagnostic snapshot instrumentation

Use the [diagnostic snapshot procedure](SUPPORT.md#local-diagnostic-snapshots) to collect a running service queue. [Diagnostic checks](../tests/README.md#diagnostics) cover collection and teardown.
