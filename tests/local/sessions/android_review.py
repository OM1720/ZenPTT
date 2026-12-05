"""Functional Android originals; emulator sample matching makes no timing claim."""

import array
import base64
import hashlib
import json
import math
from pathlib import Path
import runpy

# Android 17 QPR2 emulator mixer with QEMU_AUDIO_DAC_FIXED_FREQ=48000.
# Calibrated on a known voice and cue before running the client.
# Quiet insertions are observable scheduler effects, never counted as media.
GAIN = 0.2535605
ERROR = 2
QUIET = 4
# The emulator can leave a quantized transient between separate AudioTracks.
# This bound applies to the cue's leading silence only, not to decoded speech.
CUE_LEAD_QUIET = 8


def completions(diagnostics):
    if not diagnostics['enabled'] or diagnostics['droppedEvents']:
        raise ValueError('Incomplete application outcome diagnostics')
    events = diagnostics['events']
    if diagnostics.get('inFlight'):
        events = diagnostics['inFlight']['events'] + events
    if [e['seq'] for e in events] != list(range(len(events))):
        raise ValueError('Application outcome diagnostics have a gap')
    mapping = {'accepted': 'complete', 'interrupted': 'partial'}
    if any(e['values'].get('frames') != 6 for e in events if e['event'] == 'transmission_finished'):
        raise ValueError('Application completed a different source frame count')
    return [mapping[e['values']['result']] for e in events if e['event'] == 'transmission_finished']


def samples(raw):
    result = array.array('h')
    result.frombytes(raw)
    return result


def channel_free():
    phase = 0.0
    result = []
    for i in range(1920):
        result.append(math.floor(math.sin(phase) * min(1, i / 48) * (1 - i / 1919) ** 2 * .22 * 32767 + .5))
        phase += 2 * math.pi * 680 / 48000
    return result


def match_signal(expected, observed, *, lead_quiet=QUIET):
    """Consume every expected sample; skip only observed samples below resolution."""
    a = next((i for i, v in enumerate(expected) if abs(GAIN * v) > lead_quiet), None)
    b = next((i for i, v in enumerate(observed) if abs(v) > lead_quiet), None)
    if a is None or b is None:
        return None
    anchor = b - a
    starts = sorted(range(max(0, anchor - 16), anchor + 17), key=lambda i: abs(i - anchor))
    for start in starts:
        if any(abs(v) > lead_quiet for v in observed[:start]):
            continue
        j, inserted = start, 0
        for value in expected:
            value *= GAIN

            def matches(v):
                return abs(v - value) <= ERROR or max(abs(v), abs(value)) <= QUIET

            while j < len(observed) and not matches(observed[j]) and abs(observed[j]) <= QUIET:
                j += 1
                inserted += 1
            if j == len(observed) or not matches(observed[j]):
                break
            j += 1
        else:
            return dict(offset=start, next=j, quiet_insertions=inserted)
    return None


def match_channel_free(observed):
    return match_signal(channel_free(), observed, lead_quiet=CUE_LEAD_QUIET)


def waveform(expected, observed, track_frames=None):
    if track_frames and len(track_frames) > 1:
        offset, source_offset, segments = 0, 0, []
        for count in track_frames:
            size = count * 960
            speech = match_signal(expected[source_offset:source_offset + size], observed[offset:])
            indicator = match_channel_free(observed[offset + speech['next']:]) if speech else None
            if not indicator:
                return dict(status='fail', segments=segments, timing_credit=False)
            segments.append(dict(speech=speech, indicator=indicator))
            offset += speech['next'] + indicator['next']
            source_offset += size
        ok = source_offset == len(expected) and not any(abs(v) > QUIET for v in observed[offset:])
        return dict(status='pass' if ok else 'fail', segments=segments, gain=GAIN,
                    sample_error_lsb=ERROR, quiet_limit_lsb=QUIET, cue_lead_quiet_lsb=CUE_LEAD_QUIET,
                    timing_credit=False)
    speech = match_signal(expected, observed)
    indicator = match_channel_free(observed[speech['next']:]) if speech else None
    ok = bool(indicator) and not any(abs(v) > QUIET for v in observed[speech['next'] + indicator['next']:])
    return dict(status='pass' if ok else 'fail', speech=speech, indicator=indicator,
                gain=GAIN, sample_error_lsb=ERROR, quiet_limit_lsb=QUIET, cue_lead_quiet_lsb=CUE_LEAD_QUIET,
                timing_credit=False)


def backlog(read, source):
    from read_originals import media
    value = json.loads(read('android-backlog.json'))
    native = json.loads(read('android-native.json'))
    wire = value['wire']['events']
    if (value['wire']['failure'] is not None or native['wire']['events'][:len(wire)] != wire
            or native['capture']['events'][:len(value['capture']['events'])] != value['capture']['events']):
        raise ValueError('Held FIFO observation differs from the final native originals')
    received, messages = [], []
    for event in wire:
        if event['event'] == 'receive_binary':
            received.extend(media(base64.b64decode(event['base64'], validate=True)))
        elif event['event'] in ('send_text', 'receive_text'):
            messages.append((event, json.loads(base64.b64decode(event['base64'], validate=True))))
    seals = [e['ordinal'] for e, m in messages if e['event'] == 'receive_text' and m['type'] == 'burst_sealed']
    pings = {(e['socket'], m['id'], m['client_send_ms']) for e, m in messages
             if e['event'] == 'send_text' and m['type'] == 'ping'}
    heartbeat = bool(seals) and any(e['ordinal'] > max(seals) and m['type'] == 'pong'
                 and (e['socket'], m['id'], m['client_send_ms']) in pings
                 for e, m in messages if e['event'] == 'receive_text')
    ok = (received == source and len(source) == 6 and heartbeat
          and value['hold'] == dict(entered=True, released=False)
          and value['release'] == dict(entered=True, released=True)
          and value['state']['queuedFrames'] > 0 and value['state']['observer']['pcmBytes'] == 0
          and not any(e['event'] == 'device_consumed_callback' for e in value['capture']['events']))
    return dict(status='pass' if ok else 'fail', frames=len(received), timing_credit=False)


def native_capture(read, client, source, role):
    assignment = json.loads(read('assignment.json'))
    native = json.loads(read('android-native.json'))
    state = json.loads(read('android-state.json'))
    wire, trace = native['wire'], native['capture']
    if (native['job'] != assignment['channel'].removeprefix('ACCEPT.').lower()
            or native['channel'] != assignment['channel'] or 'android:' + native['build'] != assignment['build']
            or native['sourceMode'] != 'controlled-after-native-read' or native['sourceFrames'] != 6
            or wire['failure'] is not None or not wire['events']
            or [e['ordinal'] for e in wire['events']] != list(range(1, len(wire['events']) + 1))
            or trace['observer_closed'] is not True or trace['dropped_events'] != 0
            or [e['ordinal'] for e in trace['events']] != list(range(1, len(trace['events']) + 1))
            or b'OK (1 test)' not in read('instrumentation.log')
            or json.loads(read('browser-finished.json')) != {'ok': True}):
        raise ValueError('Incomplete or foreign Android originals')
    actual = []
    for event in wire['events']:
        kind = event['event']
        if kind not in ('send_text', 'send_binary', 'receive_text', 'receive_binary'):
            continue
        binary = kind.endswith('binary')
        raw = base64.b64decode(event['base64'], validate=True)
        actual.append(('send_enter' if kind.startswith('send') else 'receive', binary,
                       event['base64'] if binary else raw.decode(), event['socket']))
    journal = [(e['event'], e['binary'], e['data'], e['transport']) for e in client]
    if actual != journal or base64.b64decode(native['pcmS16le48k'], validate=True) != read('client-output.s16le'):
        raise ValueError('Android projection differs from native network/PCM originals')
    healthy = (state['status'] == 'Ready' and not any(state[k] for k in
                  ('capturing', 'captureError', 'queuedFrames', 'trackActive', 'pttError'))
               and native['state']['error'] in ((None, 'multiple_bursts') if assignment['bursts'] > 1 else (None,)))
    result = dict(status='pass' if healthy else 'fail', wire_events=len(actual), native_closed=True)
    if role == 'send':
        from full_review import rows
        outcomes = [e['result'] for e in rows(read, 'client-events') if e['event'] == 'source_result']
        if outcomes != completions(json.loads(read('android-diagnostics.json'))) or not outcomes:
            raise ValueError('Sender outcome differs from actual application diagnostics')
        expected = [math.floor(10000 * math.sin(2 * math.pi * hz * i / 16000) + .5)
                    for hz in (900, 1500, 2100, 2700, 3300, 3900) for i in range(320)]
        parts = [*json.loads(read('android-prior-bursts.json')), native]
        bursts = list(dict.fromkeys(f['burst'] for f in source))
        ok = len(parts) == len(bursts) == assignment['bursts']
        for part, burst in zip(parts, bursts):
            pcm = base64.b64decode(part['encoderS16le16k'], validate=True)
            reference = [base64.b64decode(p, validate=True).hex() for p in part['referencePackets']]
            capture = part['capture']
            final = [e for e in capture['events'] if e['event'] == 'producer_final_frozen']
            ok = ok and (all(part[k] == native[k] for k in ('job', 'channel', 'build', 'sourceMode', 'sourceFrames'))
                  and capture['observer_closed'] is True and capture['dropped_events'] == 0
                  and [e['ordinal'] for e in capture['events']] == list(range(1, len(capture['events']) + 1))
                  and len(pcm) == 3840 and len(base64.b64decode(part['microphoneS16le16k'], validate=True)) == len(pcm)
                  and part['encoderPcmSha256'] == hashlib.sha256(pcm).hexdigest()
                  and all(abs(a - b) <= 1 for a, b in zip(samples(pcm), expected))
                  and reference == [f['payload'] for f in source if f['burst'] == burst] and len(final) == 1
                  and final[0]['final_next_sequence'] == 6 and final[0]['burst_id'] == burst)
        result.update(status='pass' if healthy and ok else 'fail', source_frames=6 * len(parts),
                      source_scope='controlled PCM after AudioRecord; physical microphone excluded')
    return result


def output(read, expected):
    native = json.loads(read('android-native.json'))
    # Preserve the maintained independent device-head/credit checker.
    here = Path(__file__).resolve().parent
    owner = here / 'android-playback-reader.py'
    if not owner.is_file():
        owner = here.parent / 'observations/runner/android-playback-reader.py'
    playback = runpy.run_path(str(owner))['android_playback'](native['capture'], len(expected), multiple_tracks=True)
    submitted = [e for e in native['capture']['events'] if e['event'] == 'playback_packet_submitted']
    if [(e['burst_id'].split('/')[-1], e['packet_sha256']) for e in submitted] != [
            (f['burst'], hashlib.sha256(bytes.fromhex(f['payload'])).hexdigest()) for f in expected]:
        raise ValueError('Device playback credit belongs to different wire packets')
    raw = read('android-output.s16le')
    meta = json.loads(read('android-output.json'))
    if (meta['format'] != 's16le/48000/mono' or not meta['closed'] or not meta['stop_requested']
            or meta['rpc_end'] != ['CANCELLED'] or meta['sha256'] != hashlib.sha256(raw).hexdigest()
            or meta['samples'] * 2 != len(raw) or not meta['packets']
            or sum(p['bytes'] for p in meta['packets']) != len(raw)
            or any(p['bytes'] <= 0 or p['bytes'] % 2 for p in meta['packets'])
            or any(a['timestamp_us'] >= b['timestamp_us'] for a, b in zip(meta['packets'], meta['packets'][1:]))):
        raise ValueError('Incomplete independent emulator recording')
    frames = [t['frames'] for t in playback.get('tracks', [playback])]
    if 'drain_packet' in meta or 'postroll_samples' in meta:
        start = meta.get('drain_packet')
        required = sum(frames) * 960 + len(channel_free()) * json.loads(read('android-state.json'))['completedChannelFreeCues']
        if (type(start) is not int or not 0 <= start < len(meta['packets'])
                or meta.get('postroll_samples') != required
                or json.loads(read('audio-stop.json')).get('postroll_samples') != required
                or sum(p['bytes'] for p in meta['packets'][start:]) < 2 * required):
            raise ValueError('Incomplete independent emulator output drain')
    return dict(waveform(samples(read('client-output.s16le')), samples(raw), frames), device_playback=playback)
