"""Strict trace checks; independent acoustic/wire witnesses remain separately mandatory."""

import base64
import hashlib
import importlib.util
from pathlib import Path
import re
import math
from collections import Counter
import struct
import uuid
import json


def missing_marker_timeout(case, stdout, *, immediate=False):
    """Check a real marker expiration before cleanup using original child observations."""
    starts = [r for r in case if r['event'] == 'marker_wait_started' and r.get('marker') == 'NEVER']
    timeouts = [r for r in case if r['event'] == 'wait_timeout']
    ready = [r for r in case if r['event'] == 'marker' and r.get('marker') == 'OUTPUT_READY']
    kills = [r for r in case if r['event'] == 'cleanup_kill']
    exits = [r for r in case if r['event'] == 'exit']
    if not all(len(rows) == 1 for rows in (starts, timeouts, ready, kills, exits)):
        raise ValueError('Native missing-marker timeout inventory differs')
    start, timeout, ready, kill, exit_row = starts[0], timeouts[0], ready[0], kills[0], exits[0]
    if any(type(start.get(key)) not in (int, float) or not math.isfinite(start[key])
           for key in ('started', 'deadline', 'monotonic')):
        raise ValueError('Native marker wait clock missing')
    if (start.get('timeout') not in ((0,) if immediate else (0, .1)) or timeout.get('wait_kind') != 'marker'
            or timeout.get('marker') != 'NEVER' or timeout.get('exit_code') is not None
            or any(timeout.get(key) != start.get(key) for key in ('started', 'deadline', 'timeout'))
            or start['deadline'] != start['started'] + start['timeout']
            or not ready['monotonic'] <= start['started'] <= start['monotonic'] <= timeout['monotonic']
            or not start['deadline'] <= timeout['monotonic'] <= kill['monotonic']
            or not ready['ordinal'] < start['ordinal'] < timeout['ordinal'] < kill['ordinal'] < exit_row['ordinal']
            or any(r.get('pid') != case[0]['pid'] for r in (start, timeout, ready, kill, exit_row))
            or b'NEVER' in stdout or b'OUTPUT_READY\npartial output' not in stdout
            or exit_row.get('exit_code') != -9 or case[-1].get('primary_failure') != 'AssertionError'):
        raise ValueError('Native missing-marker timeout evidence differs')


def shutdown(raw, parse, *, local_pipes=False):
    """Replay original native child IO/signals; script return flags are separate."""
    rows=[parse(line) for line in raw.splitlines()]
    if (not rows or [r.get('ordinal') for r in rows]!=list(range(1,len(rows)+1))
            or any(type(r.get('monotonic')) not in (int,float) or not math.isfinite(r['monotonic']) for r in rows)
            or any(a['monotonic']>b['monotonic'] for a,b in zip(rows,rows[1:]))):
        raise ValueError('Shutdown original order/clock differs')
    cases=[];active=None
    for row in rows:
        if row['event']=='child_started':
            if active is not None or type(row.get('pid')) is not int or row['pid']<=0:
                raise ValueError('Shutdown child was restarted before cleanup')
            active=[row];continue
        if active is None or row.get('pid')!=active[0]['pid']:raise ValueError('Foreign shutdown child original')
        active.append(row)
        if row['event']=='case_closed':cases.append(active);active=None
    modes=Counter(case[0]['mode'] for case in cases)
    required = (Counter({'marker-stream': 1, 'wrong-code': 1}) if local_pipes else
                Counter({'echo-clean': 1, 'echo-stuck': 1, 'library-signals': 1, 'unexpected': 1,
                         'silent': 1, 'library': 1, 'library-session': 1}))
    if active is not None or modes!=required:raise ValueError('Exact native shutdown positive/negative inventory missing')
    for case in cases:
        first,last=case[0],case[-1];mode=first['mode'];stdout=bytearray();stderr=bytearray();markers=[];signals=[];exits=[];timeouts=[];kills=[]
        if (first.get('interpreter')!=first.get('argv',[None])[0] or '--child' not in first['argv']
                or first['argv'][first['argv'].index('--child')+1]!=mode or last.get('cleanup_error')):
            raise ValueError('Shutdown actual entry/cleanup differs')
        for row in case:
            event=row['event']
            if event=='stream':
                data=base64.b64decode(row['base64'],validate=True)
                if row['stream']=='stdout':stdout.extend(data)
                elif row['stream']=='stderr':stderr.extend(data)
                else:raise ValueError('Unknown native child stream')
            elif event=='marker':
                if row['marker'].encode() not in stdout:raise ValueError('Shutdown marker was not in original child IO')
                markers.append(row)
            elif event=='signal':signals.append(row)
            elif event=='exit':exits.append(row)
            elif event=='wait_timeout':timeouts.append(row)
            elif event=='cleanup_kill':kills.append(row)
        if not markers or markers[0]['marker'] != 'CHILD_READY':
            raise ValueError('Shutdown startup marker is missing')
        if any(r.get('exit_code')!=last.get('exit_code') for r in exits):raise ValueError('Shutdown exit identity differs')
        before=[r for r in exits if not kills or r['monotonic']<kills[0]['monotonic']]
        if mode in ('echo-clean', 'echo-stuck'):
            ready = ['CHILD_READY', 'ECHO_READY']
            if mode == 'echo-stuck':
                ready.append('HANDLER_READY')
            stops = {b'ECHO_STOPPED_1', b'ECHO_STOPPED_2'}
            if ([r['signum'] for r in signals] != [15] or
                    [r['marker'] for r in markers if r['ordinal'] < signals[0]['ordinal']] != ready):
                raise ValueError('ECHO cleanup lacks its ready sessions and SIGTERM')
            trigger = signals[0]['ordinal']
            end = kills[0]['ordinal'] if kills else last['ordinal']
            output = b''.join(base64.b64decode(r['base64']) for r in case
                              if r['event'] == 'stream' and r['stream'] == 'stdout' and trigger < r['ordinal'] < end)
            if not stops <= set(output.splitlines()):
                raise ValueError('Both ECHO sessions must stop after SIGTERM and before fixture cleanup')
        elif mode.startswith('library'):
            marker={'library':'LIBRARY_TIMEOUT','library-signals':'LIBRARY_SIGNALS_RESTORED','library-session':'LIBRARY_SESSION_TIMEOUT'}[mode]
            if kills or last['exit_code']!=0 or marker.encode() not in stdout:raise ValueError('Native library cleanup/signal restoration missing')
            witness=next((row for row in markers if row['marker']==marker),None)
            if witness is None or not before or before[0]['ordinal'] <= witness['ordinal']:
                raise ValueError('Native library marker/exit ordering differs')
            if mode in ('library', 'library-session'):
                ready = next((r for r in markers if r['marker'] == 'HANDLER_READY'), None)
                if ready is None or ready['ordinal'] >= witness['ordinal']:
                    raise ValueError('Public library timeout lacks the live handler')
                if mode == 'library':
                    if ([r['signum'] for r in signals] != [15]
                            or not ready['ordinal'] < signals[0]['ordinal'] < witness['ordinal']):
                        raise ValueError('Public library timeout lacks its triggering SIGTERM')
                elif signals or b'HANDLER_READY\nSESSION_LOST\nLIBRARY_SESSION_TIMEOUT\n' not in stdout:
                    raise ValueError('Public library timeout lacks its triggering session loss')
            if mode == 'library-signals':
                actual = [parse(line.removeprefix(b'RESTORED ')) for line in bytes(stdout).splitlines()
                          if line.startswith(b'RESTORED ')]
                expected_matrix = [[disposition, outcome, [2, 15] if disposition in ('custom', 'loop') else []]
                                   for disposition in ('custom', 'default', 'ignored', 'asyncio', 'loop')
                                   for outcome in ('normal', 'start_error', 'cancel', 'timeout')]
                if actual != expected_matrix:
                    raise ValueError('Incomplete Linux signal restoration or callback matrix')
        elif mode in {'unexpected','silent','wrong-code'}:
            if (last.get('primary_failure') is None or last['exit_code']!={'unexpected':71,'silent':-9,'wrong-code':72}[mode]):
                raise ValueError('Expected native harness failure was promoted')
            if mode=='unexpected' and b'standalone start failure for diagnostics' not in stderr:
                raise ValueError('Native startup failure original missing')
            if mode == 'unexpected' and (
                    kills or not before or last['primary_failure'] != 'AssertionError'
                    or b'Traceback' not in stderr or b'RuntimeError: standalone start failure for diagnostics' not in stderr):
                raise ValueError('Native startup failure stderr/exit differs')
            if mode=='wrong-code' and (kills or not before or last.get('primary_failure') != 'AssertionError' or b'WRONG_CODE_OUTPUT' not in stdout):raise ValueError('Native wrong-code original missing')
            if mode=='silent':missing_marker_timeout(case, stdout, immediate=True)
        else:
            expected = ['CHILD_READY', 'FRAGMENTED_MARKER', 'SECOND_MARKER', 'EOF_MARKER']
            if (kills or not before or last['exit_code'] != 0
                    or [r['marker'] for r in markers] != expected
                    or bytes(stdout) != b'CHILD_READY\nFRAGMENTED_MARKER\nFIRST_MARKER\nSECOND_MARKER\nEOF_MARKER'):
                raise ValueError('Native marker stream or EOF differs')
        if mode not in {'unexpected','silent','wrong-code'} and last.get('primary_failure') is not None:
            raise ValueError('Native shutdown operation failed')
        for signal_row in signals:
            if signal_row.get('signum') not in (2,15) or not any(r['event']=='signal_return' and r.get('signum')==signal_row['signum']
                    and r['ordinal']>signal_row['ordinal'] for r in case):raise ValueError('Native signal API return missing')
    if local_pipes:
        return dict(cases=len(cases), marker_stream=True, wrong_exit=True)
    return dict(cases=len(cases), signal_handlers_restored=True, startup_failure_reported=True,
                library_signal_timeout=True, library_session_timeout=True, echo_sessions_stopped=True)


def capture_tail(value, burst_id):
    events = value['events']
    if (value.get('media_protocol') != 'zenptt.v5' or value.get('dropped_events') != 0
            or value.get('observer_closed') is not True or not events):
        raise ValueError('Incomplete native capture trace')
    ordinals = [e['ordinal'] for e in events]
    if sorted(set(ordinals)) != ordinals or ordinals != list(range(1, len(events) + 1)):
        raise ValueError('Missing, duplicate or reordered capture events')
    selected = [e for e in events if e.get('burst_id') == burst_id]
    def single(name):
        rows = [e for e in selected if e['event'] == name]
        if len(rows) != 1:
            raise ValueError('Expected one ' + name)
        return rows[0]
    requested, stopped, frozen = (single(name) for name in
        ('coordinator_stop_requested', 'coordinator_stop_complete', 'producer_final_frozen'))
    if not requested['ordinal'] < stopped['ordinal'] < frozen['ordinal']:
        raise ValueError('F froze before the capture stop barrier')
    enqueued = [e for e in selected if e['event'] == 'outgoing_first_enqueue']
    final = frozen['final_next_sequence']
    if type(final) is not int or final <= 0 or [e['sequence'] for e in enqueued] != list(range(final)):
        raise ValueError('Produced count or immutable F differs')
    native_ids = {e['capture_id'] for e in events if e['event'] == 'encoder_ready'}
    if len(native_ids) != 1:
        raise ValueError('Capture must be isolated with one native identity')
    capture_id = native_ids.pop()
    native = [e for e in events if e.get('capture_id') == capture_id]
    ready = [e for e in native if e['event'] == 'encoder_ready']
    if [e['produced_index'] for e in ready] != list(range(final)):
        raise ValueError('Native ready tail differs from F')
    starts = {e['produced_index']: e for e in native if e['event'] == 'encoder_started'}
    callbacks = [e for e in native if e['event'] == 'encoder_callback_returned']
    released = [e for e in native if e['event'] == 'capture_released']
    if ([e['produced_index'] for e in callbacks] != list(range(final))
            or any(e['accepted'] is not True for e in callbacks)
            or len(released) != 1 or released[0]['accepted_frames'] != final
            or not callbacks[-1]['ordinal'] < released[0]['ordinal'] < stopped['ordinal']):
        raise ValueError('Native callbacks or capture release barrier are incomplete')
    reads = [e for e in native if e['event'] == 'record_read_complete' and e['pcm_bytes'] == 640]
    for produced, queued, callback in zip(ready, enqueued, callbacks):
        start = starts.get(produced['produced_index'])
        if (start is None or not any(e['ordinal'] < start['ordinal'] for e in reads)
                or not start['ordinal'] < produced['ordinal'] < queued['ordinal'] < callback['ordinal'] < frozen['ordinal']
                or not re.fullmatch('[0-9a-f]{64}', produced['packet_sha256'])
                or produced['packet_sha256'] != queued['packet_sha256']):
            raise ValueError('Native ready-to-first-enqueue identity or order differs')
    tail = enqueued[-1]
    if not starts[final - 1]['ordinal'] < requested['ordinal'] < tail['ordinal'] < stopped['ordinal']:
        raise ValueError('No actual in-flight encoder tail across stop was observed')
    ends = [e for e in selected if e['event'] == 'burst_end_attempt' and e['api_accepted']]
    if not ends or any(e['final_next_sequence'] != final or e['ordinal'] < frozen['ordinal'] for e in ends):
        raise ValueError('Wire end changed F or preceded producer completion')
    return dict(capture_id=capture_id, final_next_sequence=final, tail_identity=tail['packet_sha256'],
                scope='Native event chain only; independent PCM tail/consumed-head witness still required')


def bot_decisions(events):
    pending = []
    complete_count = 0
    observed = 0
    responded = set()
    for kind, event in events:
        if kind == 'local_input':
            pending.append(event)
            observed += 1
        elif kind == 'policy_decision':
            if not pending:
                raise ValueError('Decision has no local input')
            source = pending.pop(0)
            if (source['burst_id'], source['session_epoch']) != (event['burst_id'], event['session_epoch']):
                raise ValueError('Decision source identity differs')
            final = source['final_next_sequence']
            complete = (type(final) is int and final >= 0 and source['closes_burst']
                        and not source['incomplete'] and source['source_result'] == 'complete'
                        and not source['losses'] and not source['decode_errors']
                        and source['first_sequence'] == 0 and source['next_sequence'] == final
                        and source['resolved_next_sequence'] == final and source['pcm_bytes'] == final * 640)
            if source['complete_local_audio'] != complete:
                raise ValueError('Local completeness projection differs')
            identity = (source['burst_id'], source['session_epoch'])
            if event['response'] and (not complete or final == 0 or identity in responded):
                raise ValueError('Response to incomplete or empty local input')
            if event['response']:
                responded.add(identity)
            complete_count += int(event['response'])
    if pending or observed == 0:
        raise ValueError('Handler input lacks a completed policy decision')
    return dict(responses=complete_count, scope='Local policy trace only; independent source/response wire and PCM required')


def native_pcm(directory, read_record):
    """Replay retained native bytes with test-side oracles; never invoke libopus."""
    root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location('independent_native_signal', root/'scripts/test-headless-live.py')
    signal = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(signal)
    expected = {'resume', 'reset-decoder', 'new-burst', 'qrz-positive', 'qrz-gain-delay',
                'qrz-wrong-tone', 'qrz-noise', 'qrz-reordered', 'qrz-silence', 'qrz-truncated'}
    if {p.name for p in directory.iterdir()} != expected:
        raise ValueError('Exact native PCM positive and negative originals required')
    records = {}
    for name in sorted(expected):
        path = directory/name
        if path.is_symlink() or {p.name for p in path.iterdir()} != {'binding.json', 'reference.pcm', 'received.pcm'}:
            raise ValueError('Native PCM originals missing or unexpected')
        record = read_record(path/'binding.json')
        fields = {'schema', 'media_protocol', 'case', 'format', 'rate', 'files'}
        if not name.startswith('qrz-'):
            fields |= {'burst_id', 'incarnation', 'first_sequence', 'final_next_sequence', 'session_epoch', 'losses', 'decode_errors'}
        if name in {'resume', 'reset-decoder'}:
            fields |= {'packets', 'resume_next_sequence', 'resumed_first_sequence', 'decoder_preserved_at_resume', 'decoder_released'}
        if (set(record) != fields or type(record.get('schema')) is not int or record['schema'] != 1
                or record.get('media_protocol') != 'zenptt.v5'
                or record.get('case') != name or record.get('format') != 's16le-mono'
                or type(record.get('rate')) is not int or record['rate'] != 16000
                or set(record.get('files', {})) != {'reference', 'received'}):
            raise ValueError('Native PCM binding differs')
        values = {}
        for role in ('reference', 'received'):
            file = record['files'][role]
            if file.get('path') != role+'.pcm':
                raise ValueError('Native PCM role escaped its case')
            p = path/file['path']
            raw = p.read_bytes()
            if (p.is_symlink() or len(raw) % 2 or len(raw) > 16*1024*1024
                    or type(file.get('bytes')) is not int or len(raw) != file['bytes']
                    or hashlib.sha256(raw).hexdigest() != file.get('sha256')):
                raise ValueError('Native PCM original length/hash differs')
            values[role] = raw
        records[name] = record, values
    resume, pcm = records['resume']
    next_burst, next_pcm = records['new-burst']
    reset, reset_pcm = records['reset-decoder']
    packets = resume.get('packets', [])
    if (not packets or any(not 1 <= len(base64.b64decode(p, validate=True)) <= 1275 for p in packets)
            or resume.get('final_next_sequence') != len(packets)
            or len(pcm['reference']) != len(packets)*640
            or resume.get('resume_next_sequence') != 10 or resume.get('resumed_first_sequence') != 9
            or resume.get('decoder_preserved_at_resume') is not True or resume.get('decoder_released') is not True
            or any(type(row.get(k)) is not int for row in (resume, next_burst, reset)
                   for k in ('first_sequence', 'session_epoch', 'final_next_sequence'))
            or any(row.get('first_sequence') != 0 or row.get('session_epoch') != 0
                   or row.get('losses') != [] or row.get('decode_errors') != [] for row in (resume, next_burst, reset))
            or not resume.get('burst_id') or resume.get('burst_id') == next_burst.get('burst_id')
            or not resume.get('incarnation') or next_burst.get('incarnation') != resume['incarnation']
            or reset.get('burst_id') != resume['burst_id'] or reset.get('packets') != packets
            or reset.get('incarnation') != resume['incarnation'] or reset.get('final_next_sequence') != len(packets)
            or next_burst.get('final_next_sequence') != len(packets)
            or pcm['received'] != pcm['reference'] or next_pcm != pcm
            or reset_pcm['reference'] != pcm['reference'] or reset_pcm['received'] == pcm['reference']):
        raise ValueError('Native resume/decoder-reset/new-burst PCM or range witness differs')
    reference = records['qrz-positive'][1]['reference']
    if not reference or any(values['reference'] != reference for name, (_, values) in records.items() if name.startswith('qrz-')):
        raise ValueError('Native signal controls use different references')
    positives, negatives = {}, []
    for name, (_, values) in records.items():
        if not name.startswith('qrz-'):
            continue
        try:
            verdict = signal.assert_qrz_audio(reference, values['received'])
        except AssertionError:
            if name in {'qrz-positive', 'qrz-gain-delay'}:
                raise ValueError('Native signal positive failed independent replay: '+name) from None
            negatives.append(name)
        else:
            if name not in {'qrz-positive', 'qrz-gain-delay'}:
                raise ValueError('Native signal corruption accepted by independent replay: '+name)
            positives[name] = verdict
    return dict(resumed_frames=len(packets), new_burst_frames=len(packets), decoder_reset_rejected=True,
                signal_positives=positives, rejected_corruptions=sorted(negatives))
