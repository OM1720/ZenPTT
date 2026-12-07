# Ubuntu deployment

Status: current

Purpose: build, install, update and operate the supported public
ZenPTT deployment.

Audience: release owners and server operators.

Authority: this document owns the supported public installation, activation,
operation, and verification procedure.

Code anchors: `scripts/install-update.sh`, `scripts/build-hosting-package.ps1`,
`compose.yaml`, `Caddyfile`, and `server.env`.

Update when: the hosting package, installer lifecycle, runtime paths, deployment
topology or operator commands change.

ZenPTT uses one Ubuntu 24.04 host with Docker Compose. Caddy is the only
public container and terminates TLS. FastAPI port 8000 remains private to the
Compose network.

## Production target

- public DNS: the `ZENPTT_DOMAIN` value on the first line of `server.env`;
- installation directory: `/opt/zenptt`;
- Docker Compose project: `zenptt`;
- application service: `zenptt-server`;
- persistent volumes: `zenptt_caddy-config`, `zenptt_caddy-data`, and
  `zenptt_diagnostics-data`.

The first line of `server.env` is the authoritative production DNS setting. Treat
changes to the installation directory, Compose project, service name, or volume
namespace as deployment contract changes and update the configuration, installer,
tests, and this document together.

## Prerequisites

- a real DNS name controlled by the operator;
- an Ubuntu 24.04 host with an SSH key;
- a firewall that allows the required ports;
- a Windows build computer with Docker, JDK/Android SDK, PowerShell, and the
  project virtual environment;
- ignored `private/secrets/android/signing.properties` configured with the existing distribution
  signing identity; see [ANDROID_BUILD.md](ANDROID_BUILD.md#signing-and-reproducibility).

Size the host for the configured container ceilings. Current ceilings and their
sources are in [`CONFIGURATION.md`](CONFIGURATION.md).

## Automated update of the existing stand

Resolve the existing ZenPTT stand from `ZENPTT_DOMAIN` in the ignored
`private/secrets/server.env` on the release workstation.

For an authorized update from the qualified Windows workstation, use
[supervise-release.ps1](../scripts/supervise-release.ps1) with the
[combined release command](#windows-release-timing-isolation). It starts
`release-to-stand.py`, which runs `test-local.ps1 -All` as part of the release.
After installation and [unattended stand acceptance](#unattended-stand-acceptance),
[close version acceptance](TESTING.md#close-version-acceptance) to record the result.

Use the Windows development checkout with Docker, Chrome, the project virtual
environment and the qualified local Android emulator. Set `ZENPTT_LOCAL_ANDROID`
to its settings JSON or pass `--android-settings <file>`. Use the current
emulator serial and registration file and install the signed application and
instrumentation APKs recorded in `apk-provenance`. The debug pair must match the
current Android inputs. Pass the signed release APK's separate provenance to
`--release-apk-provenance` for a new candidate. [Record both APK manifests](ANDROID_BUILD.md#record-apk-provenance) from their own frozen builds. See the [local client prerequisites](../tests/TESTING.md#local-client-sessions)
for the SDK, gRPC capture and audio setup. Keep the local release APK and
metadata available as the signing reference. For the first build in a fresh
checkout with an empty release directory, set the trusted `certificate_sha256`
and `bootstrap_version_floor` in the ignored `private/checks/android-identities.json`.
Use a version code greater than that floor. See the [APK build and signing
procedure](ANDROID_BUILD.md#versioning-and-apk-updates).

The first line of `private/secrets/server.env` supplies the Android APK's default WSS
address. Keep that input fixed when building packages. Pass an ignored file
under the checkout with `--target-env` if the installation needs its own
environment. Its `ZENPTT_DOMAIN` drives packaging and HTTPS checks. For
deployment, load the SSH key in Pageant, put PuTTY's `plink` and `pscp` on PATH,
and use the stand's trusted SSH host key fingerprint. The command uses `root@<stand-domain>` and
`/opt/zenptt` with this configuration. To route SSH through a different name
for the same host, pass `--ssh-target root@HOST`.

Verify Pageant authentication with `plink -batch -agent -hostkey <fingerprint>`
against the selected host from the same authorized Windows execution context
that will run the deployment. A sandboxed process listing or failed sandboxed
SSH probe only describes that context's visibility and access. Run the
deployment-context probe before requesting any key action from the operator.

To produce a locally verified candidate, run the release script without `--deploy`.

```powershell
.\.venv\Scripts\python.exe -B .\scripts\release-to-stand.py --release-apk-provenance 'private/release-apk.json'
```

This command records `local-passed` on success. The release script uses the
already built APK pair, verifies the application's signing certificate against
the previous local release and stages
the exact release APK through `publish-apk.ps1 -SkipBuild`. It runs the
full local battery, reuses its verified Web build, checks install and update
using the four candidate files, and runs the Android, Web and Headless software
timing stages locally. Its timing reports cover the calibrated software paths.

On a local failure, the command exits before SSH. Each invocation creates a
fresh directory under `acceptance/artifacts/releases/`. Its `result.json`
identifies the failed stage and its log. For battery failures, inspect
`local/result.json` and the failing command's log in `local/`.

The first attempt ID identifies the release. After diagnosing a local failure,
pass `--release-id <first-attempt-id>` to register the next attempt under that
release before it starts. Keep custom checks under a registered attempt as
described in the [retirement procedure](TESTING.md#artifact-retirement-and-dependent-checks).
To exercise an existing candidate, pass `--candidate-record dist/candidates/<name>/candidate.json`
with its matching build inputs present. The runner compiles Web unit tests in
isolation, tests the frozen Web output and rechecks the supplied candidate.
The hosting builder stores APK provenance beside each new candidate manifest.

With `--deploy`, the runner stages and checks the four files on the host after
a local pass, then starts the installer once in a bounded systemd job. The job records the running
version, installed files, and persistent volume identity alongside its log. The Windows runner
then verifies trusted HTTPS, exact APK and Web content and WebSocket v5.
The report records the host and systemd unit. If SSH is interrupted after
dispatch, inspect that unit and its `installer.log` and `result.json` under
`/opt/zenptt/.deliveries/<run-id>/` before invoking another update. A failed
activation stops the Compose project and preserves its volumes. If the external
endpoint check fails later, the result records the last host observation and the
failed check. Inspect that job before starting another installation.

### Unattended stand acceptance

Run the following command against the official deployed release. Supply the
same pinned SSH host key as the installer and the full Git SHA of the candidate.
Choose the accepted version from which clients upgrade. Its signed APK must be
available under `server/releases/`. For a new installation of the stand,
`release-to-stand.py --deploy --source-commit <sha> --upgrade-from-record <file>`
runs this procedure automatically after recording the installation. For an
initial release, use `--initial-release` with `--deploy --source-commit <sha>`,
or pass `--initial-release` in place of `--upgrade-from-record` below. Initial
acceptance checks clean installation, both voice directions, diagnostics,
the installed server and public ECHO. Keep the verified result and APK as the
baseline for the first real in-app upgrade. For a supervised initial install,
pass `-InitialRelease` instead of `-UpgradeFromRecord`.

```powershell
$run = "acceptance/artifacts/releases/$runId"
$output = "acceptance/artifacts/stand-probes/$runId/acceptance-01"
.\.venv\Scripts\python.exe -B scripts/accept-installed-stand.py --run $run --source-commit $releaseCommit --host-key $hostKey --android-settings $settingsPath --upgrade-from-record $baselineRecord --output $output
```

The runner compares the entire candidate snapshot with the selected Git
commit and checks the four installed files, runtime configuration, running
container sources, APK, public HTTPS and v5 WSS. A reference client makes two
ECHO calls over one connection and compares the complete replies with decoded
PCM references. Windows needs libopus on the Headless Python library search
path. The qualified local fallback uses the x64 Wireshark 1.5.2 binary. Its
archive SHA-256 is `6765a2d2a5bb97751e463200f8cfec357be9d1d9f09ef61a9f021a5b9046dfc5`.
Extract the DLL under the ignored `private/tools/opus/1.5.2/` directory with its
archive-relative path. After verifying the DLL, discard the downloaded archive.
The checker verifies the DLL before use. [Windows archive](https://dev-libs.wireshark.org/windows/packages/opus/opus-1.5.2-1-x64-windows-ws.7z)

### Automated release Android microphone

On a read-only instance of the dedicated Android 17.2 AVD the runner installs
the previous signed APK, selects the stand and updates through the app. It
compares the installed candidate hash, verifies saved settings, exercises both
audio directions and observes the server's diagnostic policy change in Settings.
The installed acceptance runner enables collection briefly through the verified
SSH target and restores off. Run this check on the authorized stand when
collection is off. The independent
v5 listener decodes the virtual microphone's 300 Hz source using the candidate
Web codec. Encoded controls check the detector. The report records tone presence
and phase continuity separately. The emulator exits after the check.
The verifier releases the extracted WASM when its file handles close. For a
later PCM replay, extract the module again from the retained candidate ZIP and
compare it with `wasm_sha256` in the Android result. The mixer loads its gRPC
bindings in memory.

The stand runner checks the diagnostic upload against HTTP 201 and a newly
stored Android session for the release version within the observed time window.
It saves the hashes of all stage results in `result.json`. On failure the log
and partial observations stay in the output directory. To retry the installed
release use a fresh output directory. The stand check does not install a server
package. At [version closure](TESTING.md#close-version-acceptance) use the
`echo` subdirectory of the successful unattended run.

### Retire the completed stand job

When remote retirement on this target is authorized, apply the reviewed
closure manifest with `--retire-stand <trusted-host-key>` in the same Windows
Pageant session. Closure validates the deployment and both public ECHO results
first. It checks the active package and staging files, stops the exact completed
installer unit, waits for its finalizer, and records the finalizer result and
container identities. It then removes that verified staging directory and
checks the running services and public endpoints again. The release lock and
pending closure journal bind collection and retirement to the same attempt.
Resume an interrupted closure with the same manifest and host key.

When stand retirement is deferred, set `delivery.retain_stand` in the manifest
to the reason. Preserve `result.json`, `installed.json`, `installer.log` and
`stand-job.json` using the run's reviewed `keep_files` hashes, or retain the
run if an investigation needs it in place. The compact
record identifies the retained unit. A failed or ambiguous installation needs
reconciliation against its own unit and original failure before retirement.

### Windows release timing isolation

The existing release workstation qualified its Android 17.2 AVD with the
host GPU renderer (`-gpu host`) and the audio and memory settings in the
[local client prerequisites](../tests/TESTING.md#local-client-sessions). Keep
the hashed APK pair installed and verify that Android is booted and its ADB
serial and emulator registration match the release settings. Use a single-use
Gradle process and the native Docker Desktop context in the release shell.

```powershell
$env:DOCKER_CONTEXT = 'desktop-linux'
Remove-Item Env:BUILDX_BUILDER -ErrorAction SilentlyContinue
$env:GRADLE_OPTS = "$env:GRADLE_OPTS -Dorg.gradle.daemon=false".Trim()
```

The release runner records the native worker in
`<run-directory>/buildkit/docker-ownership.json`. Its child build commands
use that worker through `ZENPTT_RELEASE_CACHE_OWNER`. Keep the native context
for daemon-local base images and the qualified timing environment. After
the local stages, review the sealed cache IDs using the
[BuildKit ownership procedure](TESTING.md#artifact-retirement-and-dependent-checks)
before preparing the delivery closure manifest.

For the combined local release and stand run, use the maintained phase
supervisor with the configured, running timing AVD. It monitors the release
process, pauses the registered AVD during the local Web checks, resumes it for
Android measurements and shuts it down before Web timing. It sets
`AboveNormal` priority on the release runner's Chrome and Node descendants
during the qualified phases. Its output directory contains the runner logs
and the phase observations. After the local and installation stages the
runner starts unattended acceptance on its own temporary AVD.

```powershell
pwsh -File scripts/supervise-release.ps1 -SettingsPath $settingsPath -OutputDirectory $freshLogDirectory -ReleaseApkProvenance $releaseApkRecord -HostKey $hostKey -SourceCommit $releaseCommit -UpgradeFromRecord $baselineRecord
```

For an existing candidate use `-Candidate` in place of `-ReleaseApkProvenance`.
For an authorized working-tree pilot deployment, omit `-SourceCommit` and the
upgrade or initial-release option. The supervisor still runs the local battery,
exact installer checks, and public endpoint verification. Apply the pilot's
separately defined installed checks to that deployment record.
The measurement criteria and controls are defined in the
[Web](../tests/TESTING.md#detailed-browser-trace-and-additional-runtime-observations),
[Headless](../tests/TESTING.md#local-headless-timing) and
[Android](../tests/TESTING.md#local-android-software-timing) procedures.

## Build the delivery package

Pass the release APK provenance that matches the candidate source. The builder
verifies its source inventory, signature, manifest and exact bytes. It freezes
the selected environment with the candidate. Keep the environment file in an
ignored location under the checkout. By default the builder uses
`private/secrets/server.env`.

```powershell
.\scripts\build-hosting-package.ps1 -ExistingAndroidApkManifest 'private/release-apk.json' -TargetEnv 'private/secrets/stand.env' -CandidateDirectory dist/candidates/change
```

Alongside `package/` the builder writes `candidate.json`. The
[candidate verifier](../scripts/delivery-pipeline.py) checks package names, hashes,
APK provenance, pinned Caddy image and frozen source inputs. Run the
[installer lifecycle](../tests/TESTING.md#installer-and-shell-gates) against the
exact candidate bytes when changing the hosting package. Transfer the verified
bytes and retain a separate result for each destination.

Successful construction creates exactly four files in the candidate's `package/`:

- `install-update.sh`;
- `zenptt.apk`;
- `server.env`;
- `zenptt-server.zip`.

The target ZIP contains the server and minimal Echo headless runtimes, the
standard Caddy image reference and configuration, the root download page,
the compiled web client and its licenses under `web/dist`,
release metadata, log collector, and a manifest binding the server bundle to
the APK version, size, and SHA-256. The APK is already signed; never copy an
Android signing key to the server.

Caddy opens the web client directly at `/`; `/web/` remains available. The Main
footer downloads Android, with the hosted APK version shown on hover.

The required `echo-supervisor` image is built from the bundled minimal headless runtime.
The QRZ developer example, its Compose profile, code, and PCM remain in the source
checkout and are rejected if present in the production ZIP.

### Browser hosting

Caddy serves the compiled client from a read-only mount at `/` and `/web/`,
redirects `/web` to `/web/` and returns 404 for missing assets. Main and Settings
use in-memory navigation. HTML, manifest, icons and license notices revalidate.
Successful hashed JS, CSS and WASM responses are immutable for one year.
Caddy sets the content types and `nosniff`. The web CSP allows same-origin
scripts, styles, images, manifest and connections, plus `wasm-unsafe-eval` for
the codec. Build tools run only during construction.

The installer compares served web files with the staged files, including the
manifest, icons, licenses and compiled assets. Failed activation stops the service
and preserves persistent volumes.

## Prepare the host

1. Prepare an Ubuntu 24.04 LTS host and add the administrator SSH key.
2. Point the DNS A record at the host IPv4 address and wait for propagation.
3. Allow TCP 80 and 443 from the internet.
4. Allow TCP 22 only from the administrator's address or trusted network.
5. Copy the four delivery files to one directory, normally `/opt/zenptt`.

The installer rejects reserved example domains. Caddy needs the real DNS record
and publicly reachable ports 80/443 before certificate issuance can succeed.
Do not publish port 8000 in Docker or the host firewall.

## Install or update

Use the same command for first installation and every update:

```console
cd /opt/zenptt
sudo bash install-update.sh
```

The command uses a transient systemd service. Manual runs and stand jobs share an
installation lock in the deployment directory. An overlapping launch is rejected
before it reads or replaces the delivery files.

For an already accepted delivery, verify the four files against its recorded hashes
and provenance before transfer and again on the host. Reuse those exact bytes; a
new destination alone does not require another build or full test gate. Keep
persistent volumes available across installations.

The installer scopes `umask 022` to public archive extraction so files remain
readable by the unprivileged container user even when the caller uses `umask 077`.
Public directories need traversal/read access (normally 0755) and public files
normally use 0644. Runtime `server.env` and private diagnostics remain restricted
to the operator. Do not solve a permission error by running the application as root
or granting 0777. Check permissions as well as file hashes when diagnosing startup.

For remote orchestration, run installation once under a bounded persistent job and
record its identity before dispatch. A lost SSH connection or expired SSH wait does
not establish the installation outcome. Inspect that same job and its retained exit
status; never repeat an ambiguous start.

On a clean Ubuntu host the script installs Docker Engine and the Docker Compose
plugin from Docker's official Ubuntu repository. It validates all four delivery
files and builds the new application image before changing the active runtime.

Activation verifies:

- internal application health;
- public Caddy health;
- release metadata;
- APK size, SHA-256, and content;
- the intended bundle version;
- ECHO supervisor readiness;
- web HTML, JavaScript, CSS, WASM and licenses match the files in the bundle.

For an update, replace all four delivery files and run the command again. The
installer prepares the candidate while the current services run. Once the build
passes, it stops the Compose project, replaces the runtime and starts the
candidate with fresh containers. Caddy state and diagnostics remain in their
named Docker volumes. The public release directory contains the active APK.
Its versioned URL and `/app/download` serve identical bytes. Other versioned
download URLs return HTTP 404.

## Failed activation and older source versions

A failure before switching leaves the active services running. After switching
starts, the installer records the original failure, attempts to save Compose
status and the last 200 timestamped log lines per service in a private
`failed-diagnostics.*` directory, and stops the project with its volumes intact.
Each diagnostic command has a 15-second deadline and a five-second termination
grace period. The installer reports incomplete collection and an unconfirmed
stop separately. The service finalizer also checks interrupted attempts, including
a timeout or a killed installer. An unresolved shutdown blocks another activation.
Use the unit journal to identify the interrupted attempt. After Docker is
available, run `sudo bash install-update.sh --finalize <attempt-id>`
to retry its cleanup. Successful activation publishes one atomic manifest at
`state/last-applied-bundle.env`.

Inspect the installer log and private diagnostics, then install a corrected
four-file delivery through the same command. To return to older source code,
use the commit SHA in its compact acceptance record, restore that source in a
separate checkout, and follow the regular build, verification and deployment
procedure. Use a new, higher `versionCode` for changed APK bytes and preserve
the signing identity. Reusing an old package may also be rejected by the
installed versionCode check.

Keep the exact four-file package for the current accepted release and one
compact result per accepted release identity in
`acceptance/artifacts/accepted-versions/`. Identical redeployments reuse the
current package. See [close version acceptance](TESTING.md#close-version-acceptance)
for promotion and retirement.

## Verify the public deployment

A successful installation prints addresses equivalent to:

```text
wss://example.your-domain.net
https://example.your-domain.net/
https://example.your-domain.net/health
```

Any WebSocket probe must offer `Sec-WebSocket-Protocol: zenptt.v5` on `/ws` and
verify HTTP 101, the selected subprotocol and `Sec-WebSocket-Accept`. A rejected
probe that omitted the required protocol is a probe defect. Use the public
certificate name with normal TLS validation. Separate endpoint reachability from
audio, physical-device and elapsed-time acceptance.

Retain the production target observations produced by `scripts/check-deployment.py`
and the corresponding frozen input manifest under `<run-directory>/deployment/`.
Verify those observations against the candidate and target profile:

```powershell
./scripts/verify-deployment.ps1 -CandidateRecord dist/candidates/change/candidate.json -TargetProfile private/secrets/production.json -RunDirectory acceptance/artifacts/change/production
```

The report covers the installed delivery, runtime and launch environment,
installer completion, port exposure, preservation, trusted TLS,
health, APK identity/ranges, web bytes and the v5 WebSocket probe.

The [automated stand procedure](#unattended-stand-acceptance) verifies the in-app
upgrade and both audio directions. Hardware-specific observations can be recorded
separately when qualifying a particular headset or phone.

The physical and reboot checks are listed in
[`MANUAL_TESTING.md`](../tests/MANUAL_TESTING.md).

## Operate the runtime

From `/opt/zenptt/runtime`:

```console
sudo docker compose --env-file server.env ps
sudo docker compose --env-file server.env logs -f
sudo docker compose --env-file server.env restart
```

The containers use `restart: unless-stopped` and should return after a host
reboot. Verify health after every host update or reboot instead of assuming the
restart policy succeeded.

Docker's local logging driver keeps five files of at most 10 MB per service.
Caddy access logs contain client IP addresses and are private operational data.
Use [`SUPPORT.md`](SUPPORT.md) for bounded log and report collection.

## Runtime hardening

The deployed topology enforces:

- Caddy-only public ingress and automatic TLS;
- HSTS, content-type, referrer, framing, and restrictive content-security headers;
- replacement of client-supplied forwarding chains;
- a 15-second deadline for Caddy to read an HTTP request body;
- the configured diagnostics byte limit before FastAPI, including for streamed
  uploads. Caddy checks a declared length directly. For bodies of unknown length
  it reads at most the 128 KiB protocol ceiling plus one byte to detect overflow;
- global/per-client WebSocket and diagnostic admission limits;
- bounded message rates, outbound queues, diagnostic files, and filesystem work;
- read-only container roots and small no-exec temporary filesystems;
- dropped capabilities, no privilege escalation, memory/PID ceilings;
- pinned Caddy image digest, pinned Python base image, and hashed Python packages.

Changes to this boundary require the Caddy/live-stack and installer gates.

## Update configuration

The local deployment configuration is `private/secrets/server.env`. Its first line must remain:

```dotenv
ZENPTT_DOMAIN=example.your-domain.net
```

To apply a changed environment file, rebuild the four-file package and run the
installer again. Do not copy only `server.env` into the active runtime; package
validation deliberately treats the delivery as one unit.

Environment values may lower but not exceed reviewed ceilings in
`server/app/security_constants.py`.

## Collect support data

From the Windows support computer:

```console
.\scripts\fetch-logs.ps1
```

The command securely runs the deployed collector and extracts a bounded bundle
under `support/inbox`. Overrides, contents, exclusions, privacy handling, and a
manual fallback are documented in [`SUPPORT.md`](SUPPORT.md).
