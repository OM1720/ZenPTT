# ZenPTT architecture

ZenPTT connects Android, browser and headless clients to one in-memory channel
registry. This guide maps runtime responsibilities. See [product requirements](docs/PRODUCT.md)
for user-visible outcomes and the [documentation index](docs/README.md) for component contracts.

## Runtime topology

```mermaid
flowchart LR
    U["Android user"] --> A["ZenPTT Android app"]
    W["Browser user"] --> T["ZenPTT browser client"]
    B["UNIWA BM008"] <-->|"SPP PTT commands / SCO audio"| A
    A <-->|"WSS: control JSON and Opus frames"| C["Caddy"]
    T <-->|"HTTPS static files; WSS control and Opus"| C
    H["Python headless bot"] <-->|"WS/WSS: protocol v5"| C
    S["Echo supervisor"] <-->|"private control WS"| F
    S -->|"one bot session per user"| F
    C -->|"trusted private proxy"| F["FastAPI / Uvicorn"]
    F --> R["In-memory channels and sessions"]
    F --> D["Diagnostics volume"]
    F --> P["Read-only APK release files"]
    C --> V2["Read-only web/dist files"]
    C --> V["Caddy certificate and config volumes"]
```

For local development Caddy listens on host port 8080 without TLS. In public
operation it listens on ports 80 and 443 and obtains the certificate. FastAPI
port 8000 is exposed only to the Compose network.

Caddy replaces `X-Forwarded-For`; the private Caddy-to-FastAPI path is the only
trusted proxy path. Running FastAPI directly on a public interface would bypass
this trust boundary and is unsupported.

## Client ownership

| Runtime | Session and input | Audio and application state |
|---|---|---|
| Android | `PttForegroundService` survives activity recreation. `ChannelViewModel` coordinates the WebSocket, `PttSession` and the shared PTT input latch. `ChannelSettingsController` validates settings and fences Ping results. `AppUpdateCoordinator` owns update presentation. | `AudioPipeline` coordinates the route, recorder, cues and playback. The headset library supplies button events independently of the communication audio device. [Android client](docs/ANDROID_CLIENT.md) · [Headset input](docs/HEADSET_PTT.md) |
| Browser | React owns drafts and rendering. One `ZenPttClient` owns the socket across Main and Settings. `PttHold` combines keyboard and pointer input. | `BrowserAudio` owns the microphone and audio context. `ReceiveBuffer` admits ordered frames. Worklet consumption returns playback credits. [Browser client](docs/WEB_CLIENT.md) |
| Headless | `HeadlessClient` owns one logical session across transport replacement. The Echo supervisor uses a private control socket and a separate client for each assignment. | The assembler hands bounded PCM to the application. The bot runner schedules handlers and sends their responses. QRZ is a separately run example. [Headless client and bots](docs/HEADLESS_CLIENT.md) |

## Server ownership

| Owner | Responsibility |
|---|---|
| Caddy and `app.run` | Public HTTP/TLS ingress and forwarding to a single Uvicorn worker. |
| `app.main` | Compose FastAPI, validate HTTP/WebSocket input and call the session manager or stores. |
| `SessionManager` and `EchoCoordinator` | Admit transports, dispatch controls, schedule recovery and coordinate private ECHO assignments. |
| `ChannelRegistry` | Serialize membership, grant the floor, admit or refuse audio atomically, and retain ordered burst history. |
| `ListenerDelivery`, `ordered_output` and `ClientSession` | Reserve listener work under the registry lock and recheck ownership and frame age at the public send boundary. Each transport has one writer. |
| Diagnostic and release stores | Validate and persist bounded reports and resolve published APK metadata and files. |

See the [server runtime and HTTP endpoints](docs/SERVER_STATE.md).

## Runtime lifecycle

A snapshot establishes membership. A sender requests the floor, obtains a grant
and transmits Opus. A listener registers its next position and takes custody of
ordered frames. Source acknowledgement, listener custody and actual playback or
application consumption are separate observations.

Transport replacement can preserve membership, a pending request and an owned
burst. A new session invalidates old sending state. Accepted receive audio keeps
its original identity through recovery and graceful drain. The [v5 specification](docs/PROTOCOL_V5.md)
defines message order, deadlines and terminal results.

## Concurrency and backpressure

- One Uvicorn worker is mandatory because channels and floor ownership are
  process-local.
- `ChannelRegistry` serializes logical membership, floor, retained-store, and
  reservation mutations with one asyncio lock.
- Connection admission is atomic across global and per-client counters.
- Every client has one ordered bounded outbound queue; a slow client is closed
  instead of growing memory without a bound.
- Receivers bound outstanding audio through consumption. Client storage
  accounting and server channel budgets are independent. See the
  [v5 custody rules](docs/PROTOCOL_V5.md#receiver-intake-and-retained-custody)
  and [server storage accounting](docs/SERVER_STATE.md#bounded-storage).
- Control and audio messages have independent per-second limits.
- ECHO uses the same burst and server memory ceilings as ordinary channels.
- Diagnostic uploads are bounded by body size, global/per-client rate,
  concurrent filesystem work and a total byte quota; there is no retention-time or file-count limit.

See [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) for concrete values.

## Persistence

The server persists only uploaded diagnostics, Caddy state, and published APK
files. Channels, sessions, floor ownership, timers, and ECHO audio exist only
in memory. No conversation audio is written to disk.

The Android client stores the server address, selected frequency and bounded
history, power-save timeout, the versioned hardware PTT configuration,
and preferred RFCOMM mode in
SharedPreferences. Service indicators are always enabled; migration removes the
obsolete service-sound preference. Downloaded
update APKs use the app cache and are not application data.

## Security and privacy boundaries

- Public deployments use TLS. Android permits cleartext only in debug builds.
  The browser uses `ws://` on local HTTP, and headless clients support private WS and public WSS endpoints.
- Caddy is the public ingress and adds TLS, security headers, request-size
  enforcement, access logging, and a trusted forwarding boundary.
- Ordinary channels use knowledge of the channel code. Resuming a session requires
  its resume token. Joining as a personal ECHO bot requires a single-use ticket.
- Strict JSON fields and binary sizes are validated independently by client and server.
- Internal exceptions are logged but never returned to clients.
- Normal channel codes are hashed in server logs and redacted in client reports.
- Audio payloads are excluded from logs and diagnostic reports.
- Containers use read-only roots, dropped capabilities, bounded resources, and
  declared writable volumes.

## Diagnostics

The Android service and browser page each own their diagnostic collector. The
Echo supervisor shares one collector across its child sessions. Uploads run over
HTTP during voice idle. The server stores accepted reports under a byte quota.
The [support contract](docs/SUPPORT.md) defines per-client limits, privacy,
receipts and retention.
