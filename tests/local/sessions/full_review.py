"""Original-only full-profile facts. No endpoint/proxy imports or queue hints."""

import array
import base64
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess

from read_originals import media
from read_revised import locate
from review_archives import decoded
from functools import lru_cache


def status(ok, **details):
    return dict(status="pass" if ok else "fail", **details)


def rows(read, name):
    raw = read(name + ".jsonl")
    receipt = json.loads(read(name + ".jsonl.receipt.json"))
    result = [json.loads(line) for line in raw.splitlines()]
    if (
        receipt["sha256"] != hashlib.sha256(raw).hexdigest()
        or not receipt["closed"]
        or receipt["lost"]
        or receipt["records"] != len(result)
        or [r["position"] for r in result] != list(range(len(result)))
    ):
        raise ValueError("Incomplete journal " + name)
    return result


def controls(journal, event):
    return [
        (r, json.loads(r["data"]) if isinstance(r["data"], str) else r["data"])
        for r in journal
        if r["event"] == event and not r["binary"]
    ]


def packets(journal, event, direction=None, *, media_direction=None, max_frames=0xffffffff):
    result = []
    for r in journal:
        if (
            r["event"] == event
            and r["binary"]
            and (direction is None or r.get("direction") == direction)
        ):
            raw = base64.b64decode(r["data"], validate=True)
            result.extend(media(raw, direction=media_direction, max_frames=max_frames))
    return result


def unique(frames):
    found = {}
    for f in frames:
        key = (f["burst"], f["sequence"])
        if key in found and found[key] != f:
            raise ValueError("Changed frame identity in source")
        found.setdefault(key, f)
    return list(found.values())


def fact(fn):
    try:
        return fn()
    except (
        ValueError,
        AssertionError,
        KeyError,
        OSError,
        IndexError,
        TypeError,
        subprocess.SubprocessError,
    ) as error:
        return dict(
            status="undetermined", reason=str(error) or "Incomplete required evidence"
        )


def browser_pcm16(raw):
    floats = array.array('f')
    floats.frombytes(raw)
    if not all(math.isfinite(v) for v in floats):
        raise ValueError('Invalid browser PCM')
    return array.array('h', (max(-32768, min(32767, math.floor(v * 32768 + .5))) for v in floats))


def browser_capture(read, client, peer, case, *, played=6, ended=1):
    """Bind actual served product, browser receives and complete post-ready render quanta."""
    before = json.loads(read('browser-before.json'))
    audio = json.loads(read('browser-audio.json'))
    render = audio['render']
    served = before['served']
    build_hash = hashlib.sha256(json.dumps(served, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    windows = before['platform'] == 'win32'
    if windows:
        runtime_hash = hashlib.sha256(json.dumps([before['os_release'], before['dll_sha256']],
                                      separators=(',', ':')).encode()).hexdigest()
        route_ok = (re.fullmatch(r'http://127\.0\.0\.1:[1-9][0-9]{0,4}/web/', before['url'])
                    and peer['device'] == 'web-windows-chrome:' + runtime_hash + ':' + before['binary_sha256'])
    else:
        route_ok = (before['platform'] == 'linux' and before['url'] == 'https://browser.test/web/'
                    and peer['device'].startswith('web-linux-chrome:'))
    if (peer['build'] != 'web:' + build_hash or not route_ok
            or not peer['device'].endswith(':' + before['binary_sha256'])
            or peer['url'] != before['url'].removesuffix('/web/').replace('http', 'ws', 1) + '/ws'
            or audio['pageUrl'] != before['url']
            or audio['collectionError'] or audio['droppedEvents'] or not render['available']
            or render['truncated'] or audio['sampleRate'] != 48000 or render['sampleRate'] != 48000):
        raise ValueError('Incomplete Chrome identity or render capture')
    urls = {'/web/' + ('' if n == 'web/dist/index.html' else n.removeprefix('web/dist/')): h
            for n, h in served.items()}
    assets = {u for u in urls if u.startswith('/web/assets/')}
    processors = {u for u in assets if u.startswith('/web/assets/processor-') and u.endswith('.js')}
    loaded = before['loaded']
    if (len(processors) != 1 or set(before['worklets']) != processors | {'/web/test-audio/audio-render-probe.js'}
            or not (assets - processors | {'/web/'}) <= loaded.keys()
            or any(loaded[u] != urls[u] for u in loaded if u in urls)):
        raise ValueError('Browser did not load the frozen product modules')
    sending = peer.get('role') == 'send'
    wire_event, audio_direction = ('send_enter', 'send') if sending else ('receive', 'receive')
    wire = [(r['transport'], base64.b64decode(r['data'], validate=True)) for r in client
            if r['event'] == wire_event and r['binary']]
    reads = [(e['socketId'], bytes(e['bytes'])) for e in audio['events'] if e['source'] == 'websocket'
             and e['direction'] == audio_direction and e['type'] == 'media']
    joins = [r['transport'] for r, m in controls(client, 'send_enter') if m['type'] == 'join']
    resumes = [(r['transport'], m['generation']) for r, m in controls(client, 'send_enter') if m['type'] == 'resume']
    if case == 'disconnect':
        snapshots = {(r['transport'], m['generation']) for r, m in controls(client, 'receive') if m['type'] == 'snapshot'}
        route_matches = (len(joins) == 1 and bool(resumes) and resumes[-1] in snapshots
                         and all(t != joins[0] for t, _ in resumes)
                         and bool(wire) and wire[0][0] == joins[0] and wire[-1][0] == resumes[-1][0])
    else:
        route_matches = len(joins) == 1 and not resumes and {r['transport'] for r in client} == set(joins)
    blocks = render['blocks']
    ready_frame = before['renderFrame']
    if type(ready_frame) is not int or ready_frame < 0:
        raise ValueError('Invalid browser render readiness frame')
    start = next((i for i, b in enumerate(blocks) if b['renderFrame'] == ready_frame), None)
    raw = base64.b64decode(render['output'], validate=True)
    if start is None or len(blocks) <= start + 1:
        raise ValueError('Missing browser render readiness interval')
    active = blocks[start:]
    first_witness = active[0]['witness']
    if type(first_witness) is not int or first_witness <= 0 or any(
            type(b['witness']) is not int or b['witness'] != first_witness + i * 128 for i, b in enumerate(active)):
        raise ValueError('Missing numbered samples during browser observation')
    # Chrome may repeat one renderFrame label, immediately restoring its phase.
    # The independently rendered sample numbers must still advance at every quantum.
    for i, block in enumerate(active):
        wanted = ready_frame + i * 128
        if block['renderFrame'] != wanted and not (0 < i < len(active)-1 and
                block['renderFrame'] == active[i-1]['renderFrame'] == wanted-128 and active[i+1]['renderFrame'] == wanted+128):
            raise ValueError('Missing browser render quantum during observation')
    if (len(raw) != len(blocks) * 128 * 4
            or any(b['offset'] != i * 128 or b['samples'] != 128 for i,b in enumerate(blocks))
            or any(b['outputSamples'] != 128 for b in active)):
        raise ValueError('Missing browser render quantum during observation')
    pcm = browser_pcm16(raw)
    if sending:
        played, ended = 0, 0
    return status(route_matches and bool(wire) and wire == reads and pcm.tobytes() == read('client-output.s16le')
                  and audio['counters']['played'] == played and audio['counters']['ended'] == ended,
                  wire_messages=len(wire), played=audio['counters']['played'],
                  observed_quanta=len(blocks)-start, chrome_version=before['version'])


def browser_backlog(read, client, source, peer):
    events = json.loads(read('browser-audio.json'))['events']
    marker, = [e for e in events if e['source'] == 'observer' and e['type'] == 'backlog_pong']
    release, = [e for e in events if e['source'] == 'observer' and e['type'] == 'release_accepted']
    wire = controls(client, 'receive')
    pong, = [r for r, m in wire if m['type'] == 'pong' and m['id'] == marker['id']
             and m['client_send_ms'] == marker['clientSend']]
    seal, = [r for r, m in wire if m['type'] == 'burst_sealed' and m['burst_id'] == marker['burst']]
    sealed, = [e for e in events if e['source'] == 'websocket' and e['type'] == 'burst_sealed']
    posted = [e for e in events if e['source'] == 'main' and e['direction'] == 'post' and e['type'] == 'frame']
    delivered = [e for e in events if e['source'] == 'main' and e['direction'] == 'release' and e['type'] == 'frame']
    played = [e for e in events if e['source'] == 'worklet' and e['type'] == 'played']
    cursors = [e['cursor'] for e in played if e['frame']]
    opened, = [e for e in events if e['type'] == 'backlog_settings_open' and e['source'] == 'observer']
    rendered, = [e for e in events if e['type'] == 'backlog_settings_rendered' and e['source'] == 'observer']
    return status(
        packets(client, 'receive') == source and len(source) == len(posted) == len(delivered) == 6
        and source[0]['burst'] == marker['burst'] == sealed['burstId'] and seal['position'] < pong['position']
        and all(e['ordinal'] < sealed['ordinal'] for e in posted)
        and sealed['ordinal'] < marker['ordinal'] < release['ordinal']
        and marker['ordinal'] < opened['ordinal'] < release['ordinal']
        and all(e['ordinal'] < rendered['ordinal'] for e in played)
        and all(e['ordinal'] > release['ordinal'] for e in delivered + played)
        and [bytes(e['packet']).hex() for e in posted] == [f['payload'] for f in source]
        and [(e['cursor'], e['packet']) for e in posted] == [(e['cursor'], e['packet']) for e in delivered]
        and [e['cursor'] for e in posted] == cursors
        and [c['nextSequence'] for c in cursors] == list(range(1, 7))
        and all(c['incarnation'] == peer['incarnation'] and c['burstId'] == marker['burst'] for c in cursors)
        and [e['frame'] for e in played] == [True] * 6 + [False] and played[-1]['cursor']['finalNextSequence'] == 6,
        held=len(posted), played=len(cursors), pong_id=marker['id'])


def browser_source(read):
    """Verify the entire known microphone waveform before evaluating its transport."""
    audio = json.loads(read('browser-audio.json'))
    blocks = audio['render']['blocks']
    raw = base64.b64decode(audio['render']['input'], validate=True)
    if len(raw) != len(blocks) * 128 * 4:
        raise ValueError('Incomplete microphone input')
    microphone = browser_pcm16(raw)
    events = [e for e in audio['events'] if e['source'] == 'worklet']
    starts = [e for e in events if e['type'] == 'capture_started']
    counts = []
    for index, start in enumerate(starts):
        next_start = starts[index+1]['renderFrame'] if index+1 < len(starts) else math.inf
        stopped = [e for e in events if e['type'] == 'stopped' and e['requestId'] == start['requestId']
                   and start['renderFrame'] <= e['renderFrame'] < next_start]
        if not stopped or any(type(e.get('captureFrames')) is not int for e in stopped):
            raise ValueError('Incomplete microphone capture')
        count = stopped[0]['captureFrames']
        # Releasing PTT and closing the burst can acknowledge the same stop twice.
        if count <= 0 or any(e['captureFrames'] != count or e.get('paddedSamples') != 0 for e in stopped[1:]):
            raise ValueError('Inconsistent microphone stop evidence')
        samples = [v for b in blocks if start['renderFrame'] <= b['renderFrame'] < stopped[0]['renderFrame']
                   for v in microphone[b['offset']:b['offset']+128]]
        first = next((i-1 for i, v in enumerate(samples) if v != 0), None)
        fixture = [math.floor(32768 * .3 * math.sin(2 * math.pi * (900 + 600 * (i // 960)) * i / 48000) + .5)
                   for i in range(5760)]
        if (first is None or first < 0 or len(samples) < first + 5760
                or any(samples[:first]) or any(samples[first+5760:])
                or samples[first:first+5760] != fixture):
            raise ValueError('The microphone did not capture all original six tones')
        counts.append(count)
    trace = json.loads(read('source-trace.json'))
    state = trace['status']
    if not state['complete'] or not state['closed'] or state['dropped'] or state['rejected'] or state['written'] != len(trace['records']):
        raise ValueError('Incomplete application source trace')
    finished = [r['values'] for r in trace['records'] if r['event'] == 'terminal' and r['values']['action'] == 'complete']
    return counts, status(bool(counts) and len(finished) == len(counts)
                          and all(type(r['success']) is bool and r['final'] == n and str(r['request']) == start['requestId']
                                  for r, n, start in zip(finished, counts, starts)),
                          outcomes=['complete' if r['success'] else 'partial' for r in finished],
                          captured_frames=counts, fixture_samples=5760 * len(counts))


def observed_output(read, role, expected, case, *, headless):
    raw = read("client-output.s16le" if role == "receive" else "meter-output.s16le")
    meta = json.loads(
        read("client-output.json" if role == "receive" else "meter-output.json")
    )
    native16 = (role == 'receive' and headless and meta['format'] == 's16le/16000/mono')
    if (
        meta["sha256"] != hashlib.sha256(raw).hexdigest()
        or meta["lost"]
        or not meta["closed"]
        or meta["samples"] * 2 != len(raw)
        or (not native16 and meta["format"] != "s16le/48000/mono")
        or meta["tap"] != "software-consumption"
    ):
        raise ValueError("Incomplete/incompatible output tap")
    output_expected = [
        f for f in expected if case != "decode_failure" or f["sequence"] != 2
    ]
    blocks = []
    for burst in dict.fromkeys(f["burst"] for f in output_expected):
        frames = [f for f in output_expected if f["burst"] == burst]
        decoder = decoded
        if native16:
            from native_pcm import decode as decoder
        native = decoder(tuple(bytes.fromhex(f["payload"]) for f in frames))
        blocks.extend(
            dict(sequence=f["sequence"], pcm=b.hex())
            for f, b in zip(frames, native)
        )
    if headless and role == "send":
        consumed = [
            (row["burst"], row["sequence"])
            for row in rows(read, "meter-events") if row["event"] == "consumed"
        ]
        expected_order = [(frame["burst"], frame["sequence"]) for frame in output_expected]
        matches = consumed == expected_order and raw == b"".join(bytes.fromhex(b["pcm"]) for b in blocks)
    else:
        matches = locate(blocks, raw) is not None
    return status(
        matches,
        expected_sequences=[f["sequence"] for f in output_expected],
        samples=meta["samples"],
    )


def observe_timing(read):
    functional = trial(read, "send", "normal", implementation="headless")
    if functional["case_status"] != "pass":
        raise ValueError("Timing input failed the ordered PCM and session checks")
    link = rows(read, "link")
    uplink = [row for row in link if row["event"] == "ingress" and row["direction"] == "up"
              and row["binary"]]
    frames = packets(uplink, "ingress", "up")
    first = next(row for row in rows(read, "meter-events") if row["event"] == "consumed")
    if (first["burst"], first["sequence"]) != (frames[0]["burst"], 0):
        raise ValueError("Meter did not observe the timed frame")
    latency_ns = first["monotonic_ns"] - uplink[0]["monotonic_ns"]
    if latency_ns < 0:
        raise ValueError("Inconsistent measurement clocks")
    boundaries = [row for row in link if row["event"] in ("calibration_start", "calibration_end")]
    if boundaries and [row["event"] for row in boundaries] != ["calibration_start", "calibration_end"]:
        raise ValueError("Calibration did not complete once")
    applied_ns = boundaries[-1]["monotonic_ns"] - boundaries[0]["monotonic_ns"] if boundaries else 0
    return dict(
        latency_ms=latency_ns / 1_000_000, applied_ms=applied_ns / 1_000_000,
        source_gaps_ms=[second["timestamp"] - first["timestamp"] for first, second in zip(frames, frames[1:])],
    )


@lru_cache(maxsize=128)
def frequency(pcm):
    samples = array.array('h', pcm)[480:960]
    if len(samples) != 480:
        raise ValueError('Incomplete decoded tone window')
    energy = sum(v * v for v in samples)
    if not energy:
        return 0
    # These fixture frequencies contain whole cycles in this sample window.
    # Compare the best sinusoidal fit with the residual signal in the same units.
    powers = {}
    for hz in (900, 1500, 2100, 2700, 3300, 3900, 4500):
        step = 2 * math.pi * hz / 48000
        real = sum(v * math.cos(step * i) for i, v in enumerate(samples))
        imag = sum(v * math.sin(step * i) for i, v in enumerate(samples))
        powers[hz] = 2 * (real * real + imag * imag) / len(samples)
    best = max(powers, key=powers.get)
    return best if powers[best] > energy - powers[best] else None


def browser_tones(blocks):
    # The microphone waveform can start at any phase inside an Opus frame.
    # frequency() inspects the second 10 ms of its argument. Slide that same
    # window by 5 ms to observe each 20 ms tone across codec boundaries.
    pcm = bytes(960) + b''.join(blocks)
    windows = (frequency(pcm[i:i + 1920]) for i in range(0, len(pcm) - 1919, 480))
    tones = [hz for hz in windows if hz not in (0, None)]
    return [hz for i, hz in enumerate(tones) if i == 0 or hz != tones[i-1]]


def completed_sources(commands, incoming, produced):
    """Bind even replayed terminal replies to their original request and grant."""
    requests = {m["request_seq"] for _, m in commands if m["type"] == "ptt_request"}
    grants = {(m["request_seq"], m["burst_id"], m["burst_index"])
              for _, m in incoming if m["type"] == "ptt_granted"}
    sealed = [m for _, m in incoming if m["type"] == "ptt_ended" and m["state"] == "sealed"]
    terminals = {(m["request_seq"], m["burst_id"], m["burst_index"]) for m in sealed}
    return (bool(produced) and terminals == grants and len(grants) == len(produced)
            and {burst for _, burst, _ in grants} == set(produced)
            and len({index for _, _, index in grants}) == len(grants)
            and len({request for request, _, _ in grants}) == len(grants)
            and all(request in requests for request, _, _ in grants)
            and all(m["result"] == "complete" and m["final_next_sequence"] ==
                    m["resolved_next_sequence"] == produced[m["burst_id"]] for m in sealed))


def trial(read, role, case, *, implementation):
    assignment = json.loads(read("assignment.json"))
    peer = json.loads(read("peer-ready.json"))
    if any(
        peer[k] != assignment[k] for k in ("role", "url", "channel", "build", "device")
    ):
        raise ValueError("Subject identity differs from assignment")
    log = rows(read, "link")
    client = rows(read, "reference")
    meter = rows(read, "meter")
    incoming = controls(client, "receive")
    snapshots_all = [m for _, m in incoming if m["type"] == "snapshot"]
    if not snapshots_all:
        raise ValueError("Missing session snapshot for the media policy")
    max_frames = snapshots_all[0]["audio_policy"]["max_burst_ms"] // 20
    source = unique(packets(client if role == "send" else meter, "send_enter",
                            media_direction=1, max_frames=max_frames))
    # Production positions and bytes originate in the sender's actual public sends.
    accepted = unique(packets(meter, "receive", media_direction=2, max_frames=max_frames)) if role == "send" else source
    if not source:
        return dict(signal=status(False, reason="No source media"), case_status="fail")
    web_send = (implementation == 'web' or
                peer['build'].startswith('web:')) and role == 'send'
    source_counts, microphone = browser_source(read) if web_send else ([6] * assignment["bursts"], None)
    source_bursts = list(dict.fromkeys(f["burst"] for f in source))
    if assignment.get("completion") == "final-burst":
        meter_marker = "meter-source-done.json" if role == "receive" else "meter-output-done.json"
        for marker in ("client-done.json", meter_marker):
            if json.loads(read(marker)).get("burst_id") != source_bursts[-1]:
                raise ValueError("Completion marker differs from final source burst: " + marker)
    layout_ok = len(source_bursts) == len(source_counts) == assignment["bursts"] and all(
        [f["sequence"] for f in source if f["burst"] == burst] == list(range(n))
        for burst, n in zip(source_bursts, source_counts)
    )
    expected = source
    def source_signal():
        observed = []
        for burst in source_bursts:
            frames = [f for f in source if f["burst"] == burst]
            blocks = decoded(tuple(bytes.fromhex(f["payload"]) for f in frames))
            observed.extend(browser_tones(blocks) if web_send else map(frequency, blocks))
        expected_hz = [
            (900, 1500, 2100, 2700, 3300, 3900)[f["sequence"]] for f in source
        ] if not web_send else [900, 1500, 2100, 2700, 3300, 3900] * len(source_bursts)
        return status(
            observed == expected_hz, observed_hz=observed, expected_hz=expected_hz
        )

    result = {}
    if web_send:
        result['microphone_source'] = microphone
        reference = json.loads(read('source-reference.json'))
        source_input = json.loads(read('browser-audio.json'))['render']['input']
        if reference['input_sha256'] != hashlib.sha256(base64.b64decode(source_input, validate=True)).hexdigest():
            raise ValueError('Reference input differs from the actual microphone')
        result['source_encoding'] = status(
            [f['payload'] for f in source] == reference['packets'] and len(reference['packets']) == sum(source_counts))
    result["source_layout"] = status(
        layout_ok, bursts=len(source_bursts), expected_bursts=assignment["bursts"]
    )
    expected_seq = [f["sequence"] for f in expected]
    result["delivery"] = status(
        accepted == expected,
        expected_sequences=expected_seq,
        observed_sequences=[f["sequence"] for f in accepted],
    )
    if role == "receive":
        receipt = packets(client, "receive", media_direction=2, max_frames=max_frames)
        if case == "duplicate":
            wanted = [frame for frame in expected for _ in range(2 if frame["sequence"] == 2 else 1)]
            result["duplicate_receipt"] = status(receipt == wanted,
                observed_sequences=[frame["sequence"] for frame in receipt],
                expected_sequences=[frame["sequence"] for frame in wanted])
        result["delivery"] = status(
            all(f in receipt for f in expected),
            expected_sequences=expected_seq,
            observed_sequences=[f["sequence"] for f in receipt],
        )
        for f in expected:
            if f not in receipt:
                result["receipt"] = status(False, missing_sequence=f["sequence"])
                break
        else:
            result["receipt"] = status(True, received_frames=len(receipt))
    else:
        result["receipt"] = status(True, received_frames=len(accepted))
    actions = [r["action"] for r in log if r["event"] == "injection"]
    result["intervention"] = status(
        actions == ([case] if case in ("disconnect", "duplicate") else []),
        actions=actions,
    )
    commands = controls(client, "send_enter")
    result["session_identity"] = status(
        bool(snapshots_all)
        and snapshots_all[0]["channel_incarnation_id"] == peer["incarnation"]
        and all(m["channel"] == assignment["channel"] for m in snapshots_all)
    )
    resumes = [m for _, m in commands if m["type"] == "resume"]
    generations = [m["generation"] for m in resumes]
    if case == "disconnect":
        joins = [m for _, m in commands if m["type"] == "join"]
        success = (
            bool(resumes)
            and all(a < b for a, b in zip(generations, generations[1:]))
            and len({m["resume_token"] for m in resumes}) == 1
            and any(s["generation"] in generations for s in snapshots_all)
            and len(joins) == 1
            and len({s["member_id"] for s in snapshots_all}) == 1
        )
        result["resume"] = status(success, generations=generations, joins=len(joins))
    pings = [(r, m) for r, m in commands if m["type"] == "ping"]
    result["heartbeat_present"] = status(len(pings) >= 2, pings=len(pings))
    outstanding = {}
    heartbeat_ok = True
    for row in client:
        if row["binary"] or "data" not in row:
            continue
        m = json.loads(row["data"]) if isinstance(row["data"], str) else row["data"]
        transport = row.get("transport")
        if transport is None:
            continue
        if row["event"] == "send_enter" and m["type"] == "ping":
            if transport in outstanding:
                heartbeat_ok = False
            outstanding[transport] = (m["id"], m["client_send_ms"])
        if row["event"] == "receive" and m["type"] == "pong":
            if outstanding.get(transport) == (m["id"], m["client_send_ms"]):
                outstanding.pop(transport)
    result["single_outstanding_ping"] = status(heartbeat_ok)
    if any(
        "transport" not in r for r in client if r["event"] in ("receive", "send_enter")
    ):
        result["single_outstanding_ping"] = dict(
            status="undetermined", reason="Missing transport identity"
        )
    if case == "backlog" and implementation == "web":
        result["backlog_fifo"] = fact(lambda: browser_backlog(read, client, source, peer))
    elif case == 'backlog' and implementation == 'android':
        from android_review import backlog
        result['backlog_fifo'] = fact(lambda: backlog(read, source))
    elif case == "backlog":
        events = rows(read, "client-events")
        consumed = [r for r in events if r["event"] == "consumed"]
        # New local captures record a prefix of the same ordered wire journal.
        # Archived captures used a monotonic ordering witness.
        ordinal = implementation == "headless" and consumed and "wire_count" in consumed[0]
        field = "position" if ordinal else "monotonic_ns"
        boundary = consumed[0]["wire_count" if ordinal else "before_ns"] if consumed else None
        arrivals = [r[field] for r in client if r["event"] == "receive" and r["binary"]]
        result["backlog_intake"] = status(
            bool(consumed)
            and bool(arrivals)
            and max(arrivals) < boundary
            and not resumes
        )
        if implementation == "headless":
            pongs = [r[field] for r, msg in controls(client, "receive") if msg["type"] == "pong"]
            result["backlog_fifo"] = status(
                receipt == expected and len(consumed) == 1 and len(source_bursts) == 1
                and bool(arrivals) and any(max(arrivals) < p < boundary for p in pongs)
                and consumed[0]["burst"] == source_bursts[0]
                and (consumed[0]["first"], consumed[0]["next"]) == (0, len(expected))
                and consumed[0]["cursor"] == [peer["incarnation"], 0, len(expected)]
            )
    if role == "receive":
        listens = [m for _, m in commands if m["type"] == "listen"]
        result["subscription"] = status(len(listens) >= 1, registrations=len(listens))
    else:
        ends = [m for _, m in commands if m["type"] == "burst_end"]
        if web_send:
            outcomes = [dict(result=value) for value in microphone['outcomes']]
        else:
            results = rows(read, "client-events")
            outcomes = [r for r in results if r["event"] == "source_result"]
        produced = dict(zip(source_bursts, source_counts))
        expect_result = "complete"
        result["source_outcome"] = status(
            len(outcomes) == len(produced)
            and all(o["result"] == expect_result for o in outcomes)
            and completed_sources(commands, incoming, produced),
            expected=expect_result,
            observed=[r["result"] for r in outcomes],
        )
        if implementation == 'web':
            result['application_outcome'] = status(microphone['outcomes'] == [expect_result])
        if implementation == 'headless':
            last = outcomes[-1] if outcomes else {}
            result["application_outcome"] = status(
                len(outcomes) == len(source_bursts) and last.get("produced_frames") == 6
                and last.get("final_next_sequence") == 6 and last.get("burst_id") == source_bursts[-1]
            )
        result["produced_tail"] = status(
            {m["burst_id"] for m in ends} == set(produced) and all(produced[m["burst_id"]] == m["final_next_sequence"]
                               for m in ends)
        )

    result['output'] = fact(lambda: observed_output(read, role, expected, case, headless=implementation == 'headless'
                                                 and peer['build'].startswith('headless:')))
    if implementation == 'web':
        result["browser_capture"] = fact(lambda: browser_capture(read, client, peer, case,
            played=len(expected), ended=len(source_bursts)))
    if implementation == 'android':
        from android_review import native_capture, output as android_output
        result['android_capture'] = fact(lambda: native_capture(read, client, source, role))
        if role == 'receive':
            result['android_output'] = fact(lambda: android_output(read, expected))

    result["signal"] = fact(source_signal)
    result["case_status"] = (
        "fail"
        if any(v["status"] == "fail" for v in result.values())
        else (
            "undetermined"
            if any(v["status"] == "undetermined" for v in result.values())
            else "pass"
        )
    )
    return result
