# ZenPTT

ZenPTT is a self-hosted push-to-talk system with an Android client, a browser
client, and a Python server. It supports half-duplex channels, personal ECHO
tests, headset hardware PTT, Bluetooth communication audio, automatic reconnect,
and support diagnostics.

The [conversation requirements](docs/PRODUCT.md#conversation-quality) define
what users should hear. All clients use [protocol v5](docs/PROTOCOL_V5.md).
See the [documentation index](docs/README.md) for component guides and the
[development cycle](docs/DEVELOPMENT_WORKFLOW.md#development-steps) for delivery.

This repository distributes source code. Android APK downloads and in-app updates
are hosted by the ZenPTT server; GitHub Releases contain source archives without
APK files. See [the user guide](docs/USER_GUIDE.md) for setup and daily use.

The Python headless runtime provides the required multi-session Echo supervisor.
A separate QRZ developer example demonstrates the public bot API without entering
the production image or server delivery. Neither requires a physical audio device;
see the [Headless client and QRZ guide](docs/HEADLESS_CLIENT.md#develop-a-bot).

A browser client at `/` (also `/web/`) supports the Halo interface, local settings, live audio,
push-to-talk, and bounded connection recovery in Chrome on Windows. See
[`docs/WEB_CLIENT.md`](docs/WEB_CLIENT.md) for isolated local startup and build checks.

The Android client connects through one WebSocket. A single-process FastAPI
server arbitrates the right to transmit and forwards Opus frames. Caddy is the
only externally exposed service and provides the local HTTP entry point or
public TLS termination.

## Requirements

- Docker Engine with its Linux engine, Docker Compose, and PowerShell for the
  browser build and local server;
- Android 17 for the client;
- Android Studio or JDK 17 plus Android SDK 37 to build the APK;
- a paired headset when testing hardware PTT and Bluetooth audio; BM008 uses SPP,
  while the common wizard checks media/HID/SPP/BLE rules; see
  [`docs/HEADSET_PTT.md`](docs/HEADSET_PTT.md).

## Start the local server and browser client

From the repository root, build the browser client before starting the stack.
The build runs in pinned Linux containers and exports the ignored `web/dist`
directory used by Caddy:

```powershell
.\scripts\build-web.ps1
```

Use a distinct Compose project and free host ports when running another
checkout on the same host. Then start the stack:

```console
docker compose --env-file server.local.env up -d --build
curl http://127.0.0.1:8080/health
```

The expected response is `{"status":"ok"}`. Open
<http://127.0.0.1:8080/> or <http://127.0.0.1:8080/web/> in Chrome on Windows.
For isolated browser development, see [the browser client guide](docs/WEB_CLIENT.md).
FastAPI port 8000 remains private inside the Docker network. A debug APK on
the same LAN connects to
`ws://<computer-LAN-IP>:8080`; an Android Emulator uses
`ws://10.0.2.2:8080`.

Stop the stack with:

```console
docker compose --env-file server.local.env down
```

## Build and install Android

Copy `server.env.example` to `private/secrets/server.env` and replace the example DNS name with
your own before building. The latter is local and is not committed. For a normal
debug build, Android uses the developer machine's debug key automatically. See
[`docs/ANDROID_BUILD.md`](docs/ANDROID_BUILD.md) for signing and updates.

On Windows:

```console
cd android
.\gradlew.bat :app:assembleDebug
adb install -r app\build\outputs\apk\debug\app-debug.apk
```

On Linux or macOS use `./gradlew` and `/` path separators. See
[`docs/ANDROID_BUILD.md`](docs/ANDROID_BUILD.md) for SDK, signing, versioning,
and build-variant details.

## Publish the APK locally

Follow [Android signing and publication](docs/ANDROID_BUILD.md#versioning-and-apk-updates)
to publish the signed release to your local server. The browser's download
control resolves the current release. Installed Android clients can check for
updates and verify the download before opening the installer.

## Use the application

Follow [`docs/USER_GUIDE.md`](docs/USER_GUIDE.md) for permissions, connection,
ECHO, normal channels, BM008, power saving, background behavior, updates, and
diagnostics.

## Run the development gate

Run the affected builds, lint and functional tests on the workstation. Use a
local emulator for connected Android checks. The [test battery index](tests/README.md)
lists commands, prerequisites and coverage.

## Deploy the public server

Follow the [deployment guide](docs/DEPLOYMENT.md) to build the four-file hosting
candidate, verify it locally and install the verified bytes on Ubuntu.

## Documentation

[`docs/README.md`](docs/README.md) routes each task to its authoritative document.
Start with [`docs/PRODUCT.md`](docs/PRODUCT.md) for product requirements or
[`ARCHITECTURE.md`](ARCHITECTURE.md) for implementation boundaries.

To report a reproducible bug, use the
GitHub Bug report form.
The [contribution guidelines](CONTRIBUTING.md) explain what reports are accepted
and how to keep private information out of public issues.

## License and security

ZenPTT source is licensed under the [MIT License](LICENSE). Bundled third-party
materials retain their own license notices in the Android and web clients.
Bug reports are accepted through GitHub Issues. External pull requests are not
reviewed. Report security vulnerabilities privately as described in
[SECURITY.md](SECURITY.md).

See the [publication workflow](docs/DEVELOPMENT_WORKFLOW.md#commit-and-publish) for versioning, source releases and Git hooks.
