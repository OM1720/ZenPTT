# ZenPTT configuration

Status: current

Purpose: describe every supported runtime and build-time setting, its ownership,
and the invariants that constrain changes.

Audience: developers and operators.

Authority: this document owns the catalog and meaning of supported settings and fixed
operational limits. Source files listed below remain authoritative for exact values.

Code anchors: `server.env.example`, `server.local.env`, `compose.yaml`, `Caddyfile`,
`server/app/settings.py`, `server/app/security_constants.py`,
`android/app/build.gradle.kts`, `web/vite.config.ts`, and Android/headless constants.

Update when: a supported setting, default, accepted range, fixed operational limit,
configuration source, or application procedure changes.

The authoritative values are the current working files named below. This
document explains their meaning; it does not create another configuration
source.

## Configuration files and precedence

| File | Use |
|---|---|
| `server.local.env` | Local Compose, cleartext Caddy on host port 8080, and development limits. |
| `server.env.example` | Public template for a self-hosted deployment. |
| `private/secrets/server.env` | Operator-specific DNS name, ports, and capacity settings. Copied to the hosting package as `server.env`. |
| `android/signing.properties.example` | Public description of the four signing fields. |
| `private/secrets/android/signing.properties` | Key path and passwords for APK publication. |
| `private/secrets/android/local.json` | Local Android testing settings. |
| `private/secrets/gh/` | GitHub CLI profile for this checkout, when used. |
| `server/app/settings.py` | Pydantic parsing, defaults, ranges, and cross-setting validation. |
| `server/app/security_constants.py` | Reviewed maximum security and capacity values. Environment files may lower but not raise them. |
| `compose.yaml` | Container resources, mounts, read-only policy, ports, and environment injection. |
| `examples/qrz_bot/compose.yaml` | Developer-only QRZ example settings and mounts. |
| `android/app/build.gradle.kts` | Android SDK levels, application version, signing, and default public server address. |
| `web/vite.config.ts` | Browser base path, local proxy, and build label. |
| `web/compose.yaml` | Isolated local browser preview and its ports. |
| Android Kotlin constants | Client protocol, reconnect, audio, and UI safety bounds. |

Git ignores `private/secrets/`. Keep the signing keystore in its `android/`
subdirectory and set `storeFile` relative to the project's `android/` directory.
Set `GH_CONFIG_DIR` to the absolute path of `private/secrets/gh` in the ZenPTT
shell when using that GitHub CLI profile. Set `ZENPTT_LOCAL_ANDROID` to the
absolute path of `private/secrets/android/local.json` after filling in the
[native test settings](../tests/TESTING.md#repeatable-windows-development-battery).

Pass the intended environment file explicitly:

```console
docker compose --env-file server.local.env up -d --build
```

`ZENPTT_ENV_FILE` in that file selects the environment file injected into the
containers. The same file also supplies Compose interpolation values.

## Compose and Caddy settings

| Variable | Local value | Public value | Meaning |
|---|---:|---:|---|
| `ZENPTT_DOMAIN` | `:80` | DNS name | Caddy site address. Replace the template value with a real DNS name. |
| `ZENPTT_ENV_FILE` | `server.local.env` | `server.env` | Environment file injected into both services. |
| `ZENPTT_HTTP_PORT` | `8080` | `80` | Host HTTP port mapped to Caddy. |
| `ZENPTT_HTTPS_PORT` | `8443` | `443` | Host HTTPS port mapped to Caddy. Local TLS is not required. |
| `ZENPTT_SERVER_MEMORY_LIMIT` | `768m` | `768m` | FastAPI container memory ceiling. |
| `ZENPTT_SERVER_PIDS_LIMIT` | `128` | `128` | FastAPI container PID ceiling. |
| `ZENPTT_CADDY_MEMORY_LIMIT` | `256m` | `256m` | Caddy container memory ceiling. |
| `ZENPTT_CADDY_PIDS_LIMIT` | `64` | `64` | Caddy container PID ceiling. |

FastAPI always listens on container port 8000 and is not published to the host.
Caddy is the only host-facing service.

Compose forces these application paths regardless of environment input:

- diagnostics: `/data/diagnostics` on the `diagnostics-data` volume;
- releases: `/data/releases` from the read-only `server/releases` bind mount.

Caddy state uses named `caddy-data` and `caddy-config` volumes.

## Headless bot settings

The QRZ configuration belongs to the developer-only example and is documented
in [the QRZ guide](HEADLESS_CLIENT.md#develop-a-bot). Neither its code, settings, nor
audio assets are part of public server deployment.

### Echo supervisor

The main `compose.yaml` always starts `echo-supervisor`; no profile is required.

| Variable | Default | Meaning |
|---|---|---|
| `ZENPTT_ECHO_MAX_SESSIONS` | `16` | Supervisor capacity; valid range is 1 through 16. |
| `ZENPTT_ECHO_LOG_LEVEL` | `INFO` | Supervisor and per-session logging threshold. |
| `ZENPTT_ECHO_MEMORY_LIMIT` | `256m` | Container memory ceiling. |
| `ZENPTT_ECHO_PIDS_LIMIT` | `32` | Container PID ceiling. |

Production uses `ws://zenptt-server:8000/ws` for bot sessions and
`ws://zenptt-server:8000/internal/echo/control` for control. These private URLs
are fixed in Compose. Each session uses two receive and send queue entries and a
4 MiB PCM budget.

Library connection and runner fields, defaults, and validation are maintained in
[HEADLESS_CLIENT.md](HEADLESS_CLIENT.md#configuration-defaults-and-validation).
The same document owns [terminal conflict recovery](HEADLESS_CLIENT.md#connection-time-and-sender-state):
a bot stopped by `payload_mismatch` remains idle until explicitly restarted.

## Conversation design choices

The [five conversation targets](PRODUCT.md#conversation-quality) govern the
human speech path. The baseline has ten separately chosen numeric inputs.

| Choices | Definition |
|---|---|
| Maximum time per grant (B), common baseline duration for L0/L/R, and frame retention time (H) | [Server profile and clock origins](#server-feature-settings) |
| Time allowed to obtain a grant from a human PTT press | [Talk and listen behavior](PRODUCT.md#talk-and-listen-behavior) |
| Ordinary channel size and total sessions per process | [Channel participants](#server-feature-settings) and [session ceiling](#server-security-and-capacity-settings) |
| Logical server storage per process | [Storage accounting and per-channel headroom](SERVER_STATE.md#bounded-storage) |
| Target bitrate of encoded speech | [v5 mono Opus profile](PROTOCOL_V5.md#authority-and-scope). Headers and retries add transport traffic. |
| Idle time before Android audio sleeps and the unit duration of the grant cue | [Power-save default](#android-runtime-constants) and [grant tone](ANDROID_CLIENT.md#server-grant-and-tone-semantics) |

The v5 frame duration and wire fields constrain interoperability. Fresh group
size, platform startup buffers, recorder warm-up and loss concealment thresholds
are implementation settings. Their suitability for conversation depends on the
measured product outcomes.

## Server feature settings

| Variable | Default/current value | Accepted range or rule | Meaning |
|---|---:|---|---|
| `MAX_CHANNEL_CODE_LENGTH` | `256` | `1..256` | Maximum normalized normal-channel code length. |
| `MAX_CHANNEL_PARTICIPANTS` | `12` | `1..12` | Maximum participants in one normal channel, including the transmitter. |
| `AUDIO_LIFETIME_MS` | `5000` | Positive safe integer; greater than `(N-1)*20` | Sender/server retention and send/retry lifetime H; no receiver-admission or playback deadline. |
| `GROUP_FRAMES` | `3` | `1..50` | Fresh uplink grouping N. |
| `INITIAL_LEASE_MS` | `3000` | Positive safe integer; greater than `N*20` | Initial floor lease L0. |
| `ACTIVE_LEASE_MS` | `3000` | Positive safe integer; greater than `N*20` | Lease after unique accepted audio L. |
| `MAX_BURST_MS` | `60000` | Multiple of 20; `1 <= B/20 <= 2^32-1` | Absolute duration B and frame endpoint M. |
| `RESUME_WINDOW_MS` | `3000` | Positive safe integer | Membership and result-retention duration R, with separate anchors. |
| `LOG_LEVEL` | `INFO` | Python logging level | Application logger threshold. |

The Android client always validates channel input against its protocol maximum
of 256 characters. Lowering the server value is compatible but causes longer
codes to be rejected by the server.

The server freezes one six-field `AudioPolicy` at construction and advertises it
on join and resume. The templates leave these six fields unset to inherit the
defaults from `server/app/protocol.py` through `Settings`. The workstation local
profile inherits the 3000 ms resume window. A deployment profile can pin its
own value, such as 30000 ms, without changing protocol or fixture defaults. Override individual
variables for a deployment. See [policy and timing definitions](PROTOCOL_V5.md#six-parameters-and-common-terms).

## Server security and capacity settings

| Variable | Current ceiling | Meaning |
|---|---:|---|
| `MAX_ACTIVE_SESSIONS` | `180` | Active WebSocket sessions admitted by one server process. |
| `MAX_ACTIVE_SESSIONS_PER_CLIENT_IP` | `30` | Active sessions admitted from one trusted client address. |
| `MAX_CONTROL_MESSAGES_PER_SECOND` | `50` | Accepted control messages per session per one-second window. |
| `MAX_AUDIO_MESSAGES_PER_SECOND` | `200` | Media envelopes admitted per session per second, including idempotent duplicates. |
| `DIAGNOSTICS_MAX_BODY_BYTES` | `131072` | Legacy diagnostic body ceiling in Caddy/FastAPI; v2 additionally has a fixed 16384-byte limit. |
| `DIAGNOSTICS_MAX_STORAGE_BYTES` | `1073741824` default | Configurable total bytes, including v1 files and temporary writes. No age/count limit; not a compiled ceiling. |
| `DIAGNOSTICS_MAX_UPLOADS_PER_MINUTE` | `512` | Global diagnostic upload attempts per rate window. |
| `DIAGNOSTICS_MAX_UPLOADS_PER_CLIENT_PER_MINUTE` | `256` | Diagnostic upload attempts per trusted client address. |
| `DIAGNOSTICS_MAX_CONCURRENT_SAVES` | `2` | Concurrent filesystem saves before FastAPI returns busy. |

An accepted public WebSocket has five seconds to establish membership, including
resume and ECHO bot admission. Pre-join pings do not extend the deadline.
ECHO issues at most two concurrent assignments per caller address, including
outstanding tickets. Queued callers retain their original admission address
across resume and remain eligible when a slot becomes available.

Cross-setting validation requires:

- per-client session limit not greater than the global session limit;
- per-client diagnostic limit not greater than the global diagnostic limit;

Raising a ceiling requires editing `security_constants.py`, rebuilding the
server image, and reviewing memory, CPU, disk, and abuse consequences. An
environment-only change may lower values but cannot exceed a reviewed ceiling.

See [server storage accounting](SERVER_STATE.md#bounded-storage) for the
process-wide budget, per-channel cap and admission rules.

Server live-media timing diagnostics use a fixed `100 ms` threshold, keep at most
`10` events per type, and track at most `30` bursts per session. These are bounded
diagnostic constants in `server/app/media_timing.py`, not deployment settings.

## Uvicorn transport settings

`server/app/run.py` fixes these non-environment values:

| Setting | Value | Reason |
|---|---:|---|
| workers | `1` | Floor ownership and channels are process-local. |
| concurrency limit | `200` | Leaves a small reserve above active WebSocket capacity. |
| maximum WebSocket message | `4096` bytes | Matches the control and binary protocol limit. |
| WebSocket receive queue | `16` | Bounds transport-side queued messages. |
| transport ping interval | `20` seconds | Detects a lost peer without application traffic. |
| transport ping timeout | `60` seconds | Allows temporary mobile and screen-off scheduling delays. |

Clients use the separate [v5 application heartbeat](PROTOCOL_V5.md#heartbeat-and-transport-recovery).
With the baseline R, its ping interval is 500 ms and its pong timeout is 1000 ms.
Presence follows [logical membership](PROTOCOL_V5.md#sessions-eligibility-and-requests).

## Android build configuration

The first line of `private/secrets/server.env` must be:

```dotenv
ZENPTT_DOMAIN=example.your-domain.net
```

`android/app/build.gradle.kts` reads that line and generates
`BuildConfig.DEFAULT_SERVER_ADDRESS` as `wss://<domain>`. The value must contain
only letters, digits, dots, and hyphens. Changing it requires rebuilding the
APK.

See the [Android build guide](ANDROID_BUILD.md) for SDK requirements, variants,
signing and version allocation.

## Browser build and local proxy

`web/vite.config.ts` sets the `/web/` asset path and the displayed `VITE_WEB_BUILD`
label at build time. The local Vite server listens on `127.0.0.1:5173` and proxies
`/ws`, `/health`, `/app/` and `/diagnostics` to Caddy. `ZENPTT_DEV_PROXY` can change that local
proxy target; its default is `http://127.0.0.1:8080`. The browser app has no
user-selectable server address. Production uses the page's origin and serves the
built files through Caddy without Vite or `ZENPTT_DEV_PROXY`. See
[`WEB_CLIENT.md`](WEB_CLIENT.md) for build and preview commands.

### Browser detailed local trace

Browser Settings uses **Collect debug logs** for detailed trace and support
uploads. It defaults off after reload. [SUPPORT.md](SUPPORT.md) defines the
upload limits and [WEB_CLIENT.md](WEB_CLIENT.md#detailed-local-trace) defines the
fixed trace limits and automation controls.

## Android runtime constants

The [Android client](ANDROID_CLIENT.md) owns route verification, capture pacing,
playback thresholds, frame credits and cue waveforms. The [v5 specification](PROTOCOL_V5.md)
defines shared media limits. Users can change the following Android settings.

| Setting | Default and persistence |
|---|---|
| Server | WSS origin generated from `private/secrets/server.env`. A saved custom address survives changes to the packaged default. |
| Power-save timeout | 10 minutes, range 1–1440 minutes. Updates migrate the packaged default and preserve custom values. |
| Frequency | `ECHO` on first launch. History retains four ordinary channels plus `ECHO`. |
| Headset | Disabled factory BM008 rule. [Saved headset settings](HEADSET_PTT.md#settings-and-persistence) define validation, deferred save, Reset and Undo. |

## Applying changes

- Server environment change: edit the selected env file and recreate containers.
- Reviewed server ceiling or launcher change: edit code, rebuild the image, and
  run the full server and Caddy gates.
- DNS/default client address change: edit the first line of `private/secrets/server.env` and
  rebuild the APK.
- Android version or client constant change: rebuild and republish the APK.
- Browser source or build setting change: rebuild `web/dist` and, for public
  deployment, the hosting package.
- Public deployment change: rebuild the four-file hosting package and run the
  installer/update procedure.

Select verification commands from the [test battery index](../tests/README.md). Deployment steps are
in [`DEPLOYMENT.md`](DEPLOYMENT.md).

The headset enabled flag also selects the communication-audio policy: Off uses the
phone microphone and loudspeaker; On prefers Bluetooth with phone fallback. Pending
changes wait for a phrase boundary in service memory and are not persisted early.

## Debug collection configuration

### Android detailed local trace

The Android acceptance observer can enable the service's default-off trace in a
debug build. The Settings switch controls support uploads. See [Android trace
ownership and collection](ANDROID_CLIENT.md#detailed-local-trace).

### Headless local structured trace

These environment settings are read by the Echo supervisor and separate QRZ example
entry point through `DebugTraceConfig.from_environment()`. Custom library callers
pass that value explicitly as `ClientConfig.debug_trace`. Without a configured
directory, local tracing creates no writer, thread or file. For a container, pass
the desired variables in a local Compose override and mount a writable output directory.

| Setting | Default | Meaning |
|---|---|---|
| `ZENPTT_DEBUG_TRACE_DIRECTORY` | unset; tracing off | Explicitly owned writable local output root; each segment gets an exclusive UUID directory. |
| `ZENPTT_DEBUG_RUN_ID` | generated UUID | Canonical UUID shared by actors in one reproduction when correlation is required. |
| `ZENPTT_DEBUG_SOURCE_SHA256` | `unknown` | 64 lowercase hexadecimal digits binding tested source; unknown is diagnostic-only. |
| `ZENPTT_DEBUG_METHOD_SHA256` | `unknown` | 64 lowercase hexadecimal digits binding the test/observer methods; unknown cannot qualify evidence. |

Library callers can toggle a configured owned trace with
`await client.set_debug_trace_enabled(bool)` and inspect `debug_trace_status()`.
Each segment is bounded to 2048 queued records, 2048 bytes per record and 64 MiB;
closure uses at most 500 ms of the remaining shutdown allowance. These are fixed
limits, not extra deployment knobs. See [HEADLESS_CLIENT](HEADLESS_CLIENT.md#opt-in-debug-collection)
and the [trace contract](HEADLESS_DEBUG_CONTRACT.md) for exact ownership, fields,
privacy and completeness rules.

### Support HTTP collector

Both headless entry points read `ZENPTT_DIAGNOSTICS_ENABLED` (default `false`).
Stock Compose forwards it to the Echo supervisor. QRZ requires an explicit service environment override.
It is independent of process log levels. Headless library clients use
`ClientConfig(diagnostics_enabled=False)`. Android/browser switches are runtime
only and default off after service/page restart.
Update a previously configured 30/10 intake limit to the new 512/256 defaults
when eight clients share an IP. Deploy server first. See [SUPPORT](SUPPORT.md).


For qualification, keep the configured source/method identities equal to the frozen
job and retain separate process closure status. Logging limits are fixed contract
values, not tuning options. Increasing them or filtering a failed original does
not repair incomplete evidence. Zero-byte budget releases produce no transition
record; all real memory/custody changes remain visible. The finite 16 MiB channel
setting belongs only to the headless test fixture; it is not a production setting.
