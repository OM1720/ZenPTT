"""Capture v5 writer-to-client WebSocket timing for offline Chrome replay."""

import argparse
import asyncio
from bisect import bisect_left
import ctypes
import hashlib
import ipaddress
import json
from math import isfinite
import math
import os
from pathlib import Path
import re
import socket
import statistics
import subprocess
import time
from urllib.parse import urlsplit
from uuid import uuid4

from websockets.asyncio.client import connect

from common import SUBPROTOCOL, save
from phone_android import active_route, require_usb
from android_driver import adb_command

# Stay below the standard 50-control-message/s ceiling. Never send catch-up pings.
PERIOD_MS = 25
SAMPLES = 1200
RESOLUTION_MS = 20
PRECISION_FAILURE = "Trace has insufficient precision or inconsistent calibration"


def analyse(rows, count):
    if len(rows) != count or count < 250:
        raise ValueError("Incomplete observation")
    lower, upper = -math.inf, math.inf
    previous = None
    for position, row in enumerate(rows):
        if len(row) != 5 or any(type(v) is not int for v in row):
            raise ValueError("Invalid timestamp tuple")
        ordinal, t1, s2, s3, t4 = row
        if (ordinal != position + 1 or t4 < t1 or s3 < s2 or
                previous and (t1 <= previous[1] or s3 < previous[3] or t4 < previous[4])):
            raise ValueError("Missing, reordered or reversed timestamp")
        # Local time minus server time. Each endpoint rounds down to milliseconds.
        lower, upper = max(lower, t1 - s2 - 1), min(upper, t4 - s3 + 1)
        previous = row
    if lower > upper:
        raise ValueError("Inconsistent clock bounds")
    cadence = statistics.median(b[3] - a[3] for a, b in zip(rows, rows[1:]))
    if not PERIOD_MS * .75 <= cadence <= PERIOD_MS * 1.5:
        raise ValueError("Server did not emit a frame-cadence stream")
    if rows[-1][3] - rows[0][3] < 5500:
        raise ValueError("Trace too short for a five-second replay window and its guard interval")
    return dict(offset_ms=(lower + upper) / 2, uncertainty_ms=(upper - lower) / 2,
                server_period_median_ms=cadence)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def observed_nr_mode(registry):
    """Only inspect current packet-data state; a display override can advertise idle 5G."""
    current = registry.partition("mPhoneCapability=")[0]
    phones = re.split(r"(?m)^\s*Phone Id=\d+\s*$", current)[1:]
    connected = [p for p in phones if re.search(r"(?m)^\s*mDataConnectionState=2\s*$", p)]
    if len(connected) != 1:
        raise ValueError("Cannot identify one connected cellular data SIM")
    phone = connected[0]
    display = re.search(r"(?m)^\s*mTelephonyDisplayInfo=.*?\bnetwork=(\w+)", phone)
    rat = display[1] if display else None
    if rat == "NR":
        return "SA"
    if rat == "LTE":
        physical = re.search(r"(?m)^\s*mPhysicalChannelConfigs=(.*)$", phone)
        if physical and re.search(r"\{mConnectionStatus=SecondaryServing,[^{}]*\bmNetworkType=NR\b", physical[1]):
            return "NSA"
        service = re.search(r"(?m)^\s*mServiceState=(.*)$", phone)
        if service:
            for entry in service[1].split("NetworkRegistrationInfo{")[1:]:
                if all(re.search(pattern, entry) for pattern in
                       (r"\bdomain=(PS|CS_PS)\b", r"\btransportType=WWAN\b", r"\bnrState=CONNECTED\b")):
                    return "NSA"
    raise ValueError("Serving NR is not confirmed on the connected data SIM")


def replay_data(path, *, variation=False):
    data = json.loads(path.read_bytes())
    if data.get("schema") == 2:
        return calibrated_replay(data, variation=variation)
    # A completed, route-checked capture can have wide clock bounds. Every other
    # failure (cadence, missing rows, route change) remains ineligible for replay.
    if variation and data.get("failure") == PRECISION_FAILURE:
        del data["failure"]
    return validate(data, variation=variation)


def calibration_parameters(profile):
    flight_ms, rate_ppm = profile["min_one_way_ms"], profile["clock_rate_ppm"]
    if (type(flight_ms) not in (int, float) or not isfinite(flight_ms) or flight_ms < 0
            or type(rate_ppm) not in (int, float) or not isfinite(rate_ppm) or rate_ppm <= 0):
        raise ValueError("Invalid route propagation or measured clock rate bound")
    return flight_ms, rate_ppm / 1_000_000


def calibrated_replay(data, *, variation=False):
    """Recompute every absolute delay from two concurrently pinned sockets."""
    if data.get("sha256") != fingerprint({k: v for k, v in data.items() if k != "sha256"}):
        raise ValueError("Invalid calibrated trace identity")
    reference = data["calibration"]
    interface = data["interface"]
    modes = interface.get("nr_modes", [])
    lte = data["scope"] == "4G" and interface["radio"] == "LTE" and not modes
    nr = (data["scope"] == "5G" and interface["radio"] == "NR" and isinstance(modes, list)
          and len(modes) == 3 and all(mode in ("SA", "NSA") for mode in modes))
    if (data["schema"] != 2 or not (lte or nr) or interface["phone_route"] != "CELLULAR"
            or interface["wifi_on"] is not False
            or reference["method"] != "concurrent-reference-v1" or reference["index"] == interface["index"]):
        raise ValueError("Invalid calibrated field route or method")
    anchors, rows = reference["rows"], data["rows"]
    if not (250 <= len(anchors) <= 2400 and 250 <= len(rows) == data["count"] <= 2400):
        raise ValueError("Incomplete calibrated trace")
    # Both streams have numbered pongs, QPC ns at the PC and truncated server ms.
    for stream in (anchors, rows):
        if any(len(row) != 5 or any(type(n) is not int for n in row) or row[1] > row[4] for row in stream):
            raise ValueError("Invalid high-resolution timestamp")
        analyse([[i, a // 1_000_000, b, c, d // 1_000_000] for i, a, b, c, d in stream], len(stream))
        if any(y[2] < x[2] or y[4] < x[4] for x, y in zip(stream, stream[1:])):
            raise ValueError("Reordered calibration or LTE timestamp")
    flight_ms, rate = calibration_parameters(reference["profile"])
    lower = [(b + 1, a / 1e6 - (b + 1) + flight_ms) for _, a, b, c, d in anchors]
    upper = [(c, d / 1e6 - c - flight_ms) for _, a, b, c, d in anchors]
    stamps = [c for _, _, _, c, _ in anchors]
    profile = []
    for _, a, b, s, d in rows:
        j = bisect_left(stamps, s)
        if j == 0 or j == len(stamps) or stamps[j] - stamps[j - 1] > 250:
            raise ValueError("Mobile sample lacks concurrent home calibration")
        earliest = s + max(offset - rate * abs(s - t) for t, offset in lower)
        latest = s + 1 + min(offset + rate * abs(s + 1 - t) for t, offset in upper)
        lo, hi = d / 1e6 - latest, d / 1e6 - earliest
        if (lo > hi or (hi - lo) / 2 > RESOLUTION_MS
                or max(lo, flight_ms) > min(hi, (d - a) / 1e6 - flight_ms + 1)):
            raise ValueError("Mobile sample exceeds clock bounds or contradicts its own RTT")
        profile.append([s - rows[0][3], (lo + hi) / 2])
    if variation:
        baseline = min(delay for _, delay in profile)
        return [[t, delay - baseline] for t, delay in profile]
    return profile


def validate(data, *, variation=False):
    rows = data["rows"]
    if (data["schema"] != 1 or data["scope"] not in ("loopback", "4G", "5G") or
            data["rows_sha256"] != fingerprint(rows) or not 250 <= data["count"] <= 2400 or
            data.get("sha256") != fingerprint({k: v for k, v in data.items() if k != "sha256"})):
        raise ValueError("Trace identity or size differs")
    if data["scope"] != "loopback" and (data.get("interface") or {}).get("phone_route") != "CELLULAR":
        raise ValueError("Missing cellular route observation")
    metrics = analyse(rows, data["count"])
    if any(metrics[key] != data[key] for key in metrics) or (not variation and metrics["uncertainty_ms"] > RESOLUTION_MS):
        raise ValueError(PRECISION_FAILURE)
    # Subtracting the fastest observed downlink cancels the unknown common clock offset.
    baseline = min(t4 - s3 for _, _, _, s3, t4 in rows) if variation else metrics["offset_ms"]
    return [[s3 - rows[0][3], max(0, t4 - s3 - baseline)] for _, _, _, s3, t4 in rows]


def field_route(args):
    require_usb(args.adb, args.serial)
    def adb(*params):
        return adb_command(args.adb, args.serial, *params)
    if active_route(adb) != "CELLULAR" or adb("shell", "settings", "get", "global", "wifi_on") != "0":
        raise ValueError("Turn off phone Wi-Fi and verify mobile data")
    command = r"""
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $a = Get-NetAdapter -Name $env:ZENPTT_TRACE_ADAPTER -ErrorAction Stop
    if (@($a).Count -ne 1 -or $a.Name -ne $env:ZENPTT_TRACE_ADAPTER -or $a.Status -ne 'Up' -or $a.PnPDeviceID -notlike 'USB\*') { throw 'Expected one active USB adapter' }
    $ip = @(Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 |
      Where-Object { $_.AddressState -eq 'Preferred' -and $_.IPAddress -notlike '169.254.*' })
    if ($ip.Count -ne 1) { throw 'Expected one usable IPv4 address' }
    @{ip=$ip[0].IPAddress; index=$a.ifIndex; alias=$a.Name} | ConvertTo-Json -Compress
    """
    raw = subprocess.check_output(["powershell", "-NoProfile", "-Command", command],
                                  env=dict(os.environ, ZENPTT_TRACE_ADAPTER=args.adapter), timeout=20)
    return json.loads(raw)


async def capture(args):
    # Request finer process timers; the fixture records the actual server cadence.
    timer = ctypes.windll.winmm if os.name == "nt" else None
    if timer and timer.timeBeginPeriod(1) != 0:
        raise RuntimeError("Windows could not enable a 1 ms timer for capture")
    try:
        await record(args)
    finally:
        if timer:
            timer.timeEndPeriod(1)


async def record(args):
    target = urlsplit(args.url)
    loopback = target.hostname in {"localhost", "127.0.0.1"}
    if target.path != "/ws" or target.query or target.username or target.password or target.fragment:
        raise ValueError("Expected a ZenPTT /ws endpoint")
    if args.control != loopback or target.scheme not in (("ws", "wss") if loopback else ("wss",)):
        raise ValueError("Controls use loopback; field capture requires verified wss")
    path = args.output
    if any(p.exists() for p in (path, path.with_suffix(".interrupted.json"), path.with_suffix(".unqualified.json"))):
        raise FileExistsError(path)
    adapter = None if loopback else field_route(args)
    rows, sent = [], {}
    count = args.samples
    if not 250 <= count <= 2400:
        raise ValueError("Expected 250..2400 messages")
    channel = "TRACE." + uuid4().hex.upper()
    loop = asyncio.get_running_loop()
    addresses = await loop.getaddrinfo(target.hostname, target.port or (443 if target.scheme == "wss" else 80),
                                       family=socket.AF_INET, type=socket.SOCK_STREAM)
    dst = addresses[0][4]
    if not loopback and not ipaddress.ip_address(dst[0]).is_global:
        raise ValueError("Field destination must be externally routed")
    ws = None
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        # This explicitly bound socket has proto=0. asyncio skips TCP_NODELAY for it.
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setblocking(False)
        if adapter:
            # Windows IP_UNICAST_IF is an interface index in network byte order.
            sock.setsockopt(socket.IPPROTO_IP, 31, adapter["index"].to_bytes(4, "big"))
            sock.bind((adapter["ip"], 0))
        try:
            await asyncio.wait_for(loop.sock_connect(sock, dst), 8)
            if adapter and sock.getsockname()[0] != adapter["ip"]:
                raise ValueError("Socket used a different local interface")
            async with connect(args.url, sock=sock, proxy=None, subprotocols=[SUBPROTOCOL],
                               compression=None, ping_interval=None, close_timeout=2) as ws:
                if ws.subprotocol != SUBPROTOCOL:
                    raise ValueError("Unexpected subprotocol")
                await ws.send(json.dumps(dict(type="join", channel=channel)))
                snapshot = json.loads(await asyncio.wait_for(ws.recv(), 5))
                if snapshot.get("channel") != channel or snapshot["type"] != "snapshot":
                    raise ValueError("Test channel admission failed")

                async def transmit():
                    for i in range(1, count + 1):
                        origin = time.perf_counter()
                        t1 = time.perf_counter_ns() // 1_000_000
                        sent[i] = t1
                        await ws.send(json.dumps(dict(type="ping", id=i, client_send_ms=t1)))
                        deadline = origin + PERIOD_MS / 1000
                        while (remaining := deadline - time.perf_counter()) > 0:
                            # A separate wait also leaves the receiver free to timestamp incoming pongs.
                            # Python 3.10's Windows event-loop clock rounds short asyncio timers to ticks.
                            await asyncio.to_thread(time.sleep, remaining)

                async def receive():
                    while len(rows) < count:
                        raw = await asyncio.wait_for(ws.recv(), 8)
                        t4 = time.perf_counter_ns() // 1_000_000
                        msg = json.loads(raw)
                        if msg["type"] == "channel_state":
                            continue
                        i = len(rows) + 1
                        if (msg["type"] != "pong" or msg.get("id") != i or
                                i not in sent or msg.get("client_send_ms") != sent[i]):
                            raise ValueError("Unexpected or unmatched reply")
                        rows.append([i, sent[i], msg["server_receive_ms"], msg["server_send_ms"], t4])

                tasks = [asyncio.create_task(transmit()), asyncio.create_task(receive())]
                try:
                    await asyncio.wait_for(asyncio.gather(*tasks), count * .07 + 15)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except BaseException as error:
            save(path.with_suffix(".interrupted.json"), dict(complete=False, rows=rows,
                 scope="loopback" if loopback else args.radio, sent_count=len(sent),
                 observed_ms=time.perf_counter_ns() // 1_000_000, close_code=ws.close_code if ws else None,
                 reason=type(error).__name__))
            raise
    value = dict(schema=1, scope="loopback" if loopback else args.radio, period_ms=PERIOD_MS,
                 interface=adapter and dict(index=adapter["index"], alias=adapter["alias"], phone_route="CELLULAR"),
                 count=count, rows=rows, rows_sha256=fingerprint(rows))
    try:
        if adapter and field_route(args) != adapter:
            raise ValueError("USB route changed")
        metrics = analyse(rows, count)
        value.update(metrics)
        value["sha256"] = fingerprint(value)
        validate(value)
    except Exception as error:
        save(path.with_suffix(".unqualified.json"), dict(**value, failure=str(error)))
        raise
    save(path, value)
    print(json.dumps(metrics))


if __name__ == "__main__":
    import sys
    if sys.argv[1:2] in (["replay-data"], ["replay-variation"]) and len(sys.argv) == 3:
        print(json.dumps(replay_data(Path(sys.argv[2]), variation=sys.argv[1] == "replay-variation")))
        raise SystemExit(0)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("output", type=Path)
    parser.add_argument("--samples", type=int, default=SAMPLES)
    parser.add_argument("--control", action="store_true")
    parser.add_argument("--radio", choices=("4G", "5G"))
    parser.add_argument("--adapter", help="Exact Windows USB network interface alias")
    parser.add_argument("--adb", help="Android SDK platform-tools adb")
    parser.add_argument("--serial", help="Authorized USB phone")
    options = parser.parse_args()
    if not options.control and not all((options.radio, options.adapter, options.adb, options.serial)):
        parser.error("Field capture needs --radio, --adapter, --adb and --serial")
    asyncio.run(capture(options))
