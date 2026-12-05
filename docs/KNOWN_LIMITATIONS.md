# Known limitations

Status: current

Purpose: list intentional constraints of the implemented ZenPTT system.

Audience: users, developers, operators, product owners, and AI coding assistants.

Authority: this document owns intentional exclusions and acknowledged operational
constraints of the current product.

Code anchors: `docs/PRODUCT.md`, `ARCHITECTURE.md`, and the affected subsystem code.

Update when: an exclusion is implemented, a supported guarantee changes, or a new
intentional constraint is accepted.

## Product scope

- Normal channel access depends on knowledge of its code. There are no user
  accounts. Session resume uses a token and personal ECHO bot admission uses a ticket.
- One client joins one channel at a time. A normal channel accepts at most the
  configured participant limit, currently 12.
- There are no names, contacts, presence list, invitations, roles, private
  calls, text messages, call history, or persistent channel metadata.
- Conversation audio is never written to disk. The server temporarily retains
  each encoded frame only through its immutable enqueue timestamp plus H in RAM.
  ECHO uses that same path; there is no disk spool or playback ACK.

## Android and browser platforms

- Android Force stop, the system Active apps stop control, and phone reboot end
  the foreground session. ZenPTT does not restart a session after boot.
- Device-specific battery managers may suspend networking during long
  screen-off periods unless unrestricted battery use is allowed.
- Installing the browser client as a web app adds a launcher icon and standalone
  window only. It does not provide guaranteed background operation, screen-off
  reception, Bluetooth PTT, notifications, wake locks, or offline operation. The
  active page retries a lost transport and joins afresh if the server rejects
  resume. An installed web app has no separate background recovery. Mobile microphone,
  playback, and lifecycle behavior remain dependent on the browser and device.
- The Android UI is phone-oriented and currently English-only. Portrait and
  landscape layouts are supported, but tablets are not a separate design target.
- APK updates are distributed by the ZenPTT server and installed through the
  Android package installer. There is no Google Play publication or silent update.

## Headless bots

- One headless bot instance serves one ordinary channel. Its response is available
  to eligible listeners under the ordinary v5 delivery rules. Two automatic responders can
  trigger an indefinite exchange; no loop detection is provided.
- Headless jobs and audio are RAM-only. There is no durable job delivery after
  restart, plugin registry, or background-handler scheduling. The Echo supervisor
  provides only bounded per-session bot lifecycle management.
- The four-file server hosting package and production headless image include the
  required Echo runtime but exclude the QRZ example code, profile, and audio.

## Recovery and delivery guarantees

The [v5 specification](PROTOCOL_V5.md) defines delivery guarantees.
[Conversation quality](PRODUCT.md#conversation-quality) has separate acoustic targets.

- A complete source receipt establishes server admission. Each listener can hear
  a different subset. Browser or device scheduling can interrupt playback even
  after complete delivery.
- A receiver plays accepted speech in order at 1x. Transport buffers can deliver
  valid frames after H. Earlier speech can delay later bursts, including a bot
  response. H places no upper bound on mouth-to-ear delay.
- Receiver capacity can pause intake while other server frames expire.
  Reconnect and listen reset preserve locally accepted speech. Process death
  loses in-memory audio. Session expiry and media expiry have independent clocks.
- `payload_mismatch` stops automatic outgoing replay until manual recovery. ECHO
  and QRZ answer only complete, unsegmented local input. A later receipt cannot
  convert an interrupted or unconfirmed send into a confirmed application result.

## Hardware and audio acceptance

- Hardware PTT learns bounded key, delimited SPP, and BLE message/state/pulse
  rules. Arbitrary binary framing, encryption, checksums, and unknown activation
  commands are not inferred. Only one setup is stored. Global media rules can
  respond to another device with the same key; ordinary HID may require the app
  on screen. Locked-screen delivery depends on Android and the accessory.
  The recommended physical wizard checks include BM008 with protocol hints
  disabled. See [HEADSET_PTT.md](HEADSET_PTT.md) and
  [HEADSET-04](../tests/MANUAL_TESTING.md#headset-04).
- SPP connection does not guarantee that Android can establish the matching
  SCO/BLE communication audio route on every device or firmware version.
- Native libopus, Bluetooth routing, battery policy, and audible timing remain
  device-dependent even though the repository provides automated and manual checks.
- RTT and PTT grant time are support diagnostics, not mouth-to-ear latency.
  Precise latency measurement requires a separate acoustic method.

## Server operation and support

- One server process is mandatory. There is no horizontal scaling or shared
  floor-control state.
- Channels, membership, and floor ownership are memory-only and disappear on
  process restart.
- Support reports and bundles are point-in-time diagnostics, not centralized
  monitoring, alerting, or backup. Rotated logs and expired reports are not recoverable.
