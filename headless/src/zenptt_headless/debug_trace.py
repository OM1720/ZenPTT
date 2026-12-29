"""Bounded, opt-in headless facts; protocol decisions stay with their owners."""

# Validates and queues scalar events for a background JSONL writer with bounded output.

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sys
import threading
import time
import uuid

from .protocol import MAX_SAFE_INTEGER

MAX_QUEUE = 2048
MAX_RECORD_BYTES = 2048
MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_STREAMS = 17
CLOSE_SECONDS = 0.5
_HEX = re.compile(r'[0-9a-f]{64}\Z')
_ALIAS = re.compile(r'[0-9a-f]{32}\Z')
_COMMON = frozenset('epoch transport generation operation request_seq incarnation burst burst_index'.split())
_ACTIONS = {
    'session': 'attempt_reserved attached join_sent resume_sent snapshot_applied resume_rejected lost detached stale_callback',
    'heartbeat': 'ping pong timeout ignored',
    'clock_sample': 'accepted rejected frozen invalidated',
    'floor': 'request cancel grant denial release producer_stop',
    'producer': 'ready enqueued closed',
    'group': 'selected waiting',
    'send': 'call return throw suppressed',
    'recovery': 'expired refused retry skip ack transport_replay',
    'terminal': 'received ignored local_result',
    'listen': 'register reset advance excluded',
    'custody': 'reserve refused stored replay gap transfer retained consumed lost',
    'decode': 'start complete loss closed',
    'budget': 'reserve refused admit release',
    'application': 'queued handler_enter handler_return response_queued response_send outcome retained',
    'supervisor': 'assignment_started revoked retiring joined failed stopping',
    'shutdown': 'requested cancelled client_stopped pending_transferred discarded complete',
}
_FIELDS = {
    'trace_start': 'source_sha256 method_sha256 package_version mode',
    'trace_limits': 'queue_slots record_bytes file_bytes streams drain_ms',
    'trace_end': 'attempted written dropped rejected errors last_data_ordinal open_streams cause',
    'stream_open': 'role',
    'stream_close': 'cause pending_events retained_frames',
    'policy_applied': 'audio_lifetime_ms group_frames initial_lease_ms active_lease_ms max_burst_ms resume_window_ms',
    'validation': 'direction category message_type size_bytes accepted cause',
    'session': 'resuming eligible_from_index next_burst_index revision',
    'heartbeat': 'ping_id c1 deadline_ms',
    'clock_sample': 'ping_id c1 s2 s3 c4 offset_ms error_ms',
    'floor': 'grant_ms lease_ms burst_deadline_ms released_at_ms drain_until_ms',
    'producer': 'sequence ready_ms source_timestamp_ms payload_bytes produced_frames requested_frames final_next_sequence interrupted',
    'group': 'first_sequence next_sequence count bytes send_after_ms',
    'send': 'call_id category message_type first_sequence next_sequence bytes',
    'recovery': 'first_sequence next_sequence ack_next pending_skip produced_frames final_next_sequence',
    'terminal': 'state result final_next_sequence resolved_next_sequence produced_frames requested_frames interrupted status',
    'listen': 'next_sequence resolved_next_sequence',
    'custody': 'first_sequence next_sequence resolved_next_sequence final_next_sequence pcm_bytes incomplete closes_burst',
    'decode': 'sequence pcm_bytes',
    'budget': 'bytes used_bytes limit_bytes owner_alias shared',
    'application': 'source_burst response_operation first_sequence next_sequence pcm_bytes status',
    'supervisor': 'child_stream active retiring',
    'shutdown': 'pending_events retained_frames',
}
_ENUMS = {
    'role': frozenset(('client', 'supervisor')),
    'mode': frozenset(('debug',)),
    'direction': frozenset(('in', 'out')),
    'category': frozenset(('control', 'media')),
    'state': frozenset(('draining', 'sealed')),
    'result': frozenset(('complete', 'partial', 'end_missing', 'canceled', 'session_lost')),
    'status': frozenset(('sent', 'interrupted', 'denied', 'rejected', 'no_response',
                         'handler_failed', 'response_sent', 'response_failed', 'custody_lost',
                         'unconfirmed', 'no_response', 'failed', 'retained', 'intake_refused')),
    'message_type': frozenset(('join', 'echo_join', 'resume', 'disconnect', 'ping', 'pong',
        'snapshot', 'resume_rejected', 'channel_state', 'ptt_request', 'ptt_cancel',
        'join_echo', 'join_echo_bot', 'burst_started', 'burst_sealed',
        'ptt_granted', 'ptt_denied', 'ptt_release', 'burst_end', 'burst_start',
        'burst_released', 'burst_gaps', 'ptt_ended', 'uplink_ack', 'uplink_skip',
        'audio_rejected', 'listen', 'listen_ack', 'listen_reset', 'downlink_gap', 'error')),
}
# Arbitrary application reasons and exception text must never enter the sink.
_CAUSES = frozenset(('normal', 'disabled', 'cancelled', 'client_stopped', 'session_lost',
    'session_changed', 'clock_discontinuity', 'invalid_clock', 'invalid_message', 'invalid_media',
    'invalid_timestamp', 'expired', 'server_busy', 'unknown_burst', 'payload_mismatch',
    'channel_busy', 'clock_sync_required', 'released', 'lease_expired', 'max_duration',
    'disconnected', 'transport_lost', 'resume_expired', 'generation_exhausted', 'counter_exhausted',
    'request_timeout', 'write_timeout', 'heartbeat_timeout', 'stale_callback', 'revoked',
    'producer_cancelled', 'encoding_or_clock_error', 'producer_stop', 'full', 'wait_elapsed',
    'byte_limit', 'replay', 'waiting', 'explicit_discard', 'queue_full', 'capacity',
    'decode_error', 'handler_error', 'handler_timeout', 'no_response', 'complete', 'partial',
    'intake_refused', 'application_loss', 'listen_reset', 'burst_gaps', 'unknown_total',
    'other_local_error', 'shutdown', 'stop', 'reset', 'unconfirmed', 'not_ready', 'socket_error',
    'invalid_resume', 'invalid_generation', 'invalid_channel', 'not_member', 'not_owner',
    'burst_limit', 'sequence_limit', 'invalid_sequence', 'invalid_request', 'floor_revoked',
    'result_expired', 'range_refused', 'before_grant', 'clock_error', 'timestamp_error',
    'resume_rejected', 'invalid_token', 'stale_generation', 'invalid_state', 'result_unavailable',
    'invalid_range', 'canceled', 'duration_limit', 'member_left', 'not_received',
    'not_eligible', 'invalid_cursor', 'production_deadline', 'grant_timeout', 'result_timeout',
    'encoding_or_protocol_error', 'encoding_error', 'capacity_exhausted', 'decode_failure',
    'collector_cancelled', 'handler_cancelled', 'handler_failure', 'rendering_failure',
    'send_cancelled', 'response_capacity', 'handler_declined', 'invalid_response', 'session_reset'))
_ALIASES = frozenset(('incarnation', 'burst', 'source_burst', 'owner_alias'))
_BOOLS = frozenset(('accepted', 'resuming', 'interrupted', 'incomplete', 'closes_burst',
                    'shared', 'clock_valid'))
_NULLABLE = frozenset(('final_next_sequence', 'send_after_ms', 'result'))


@dataclass(frozen=True)
class DebugTraceConfig:
    directory: str
    run_id: str
    source_sha256: str = 'unknown'
    method_sha256: str = 'unknown'

    def __post_init__(self):
        if type(self.directory) is not str or not self.directory.strip():
            raise ValueError('Debug trace directory is required')
        if type(self.run_id) is not str or str(uuid.UUID(self.run_id)) != self.run_id:
            raise ValueError('Debug run ID must be a canonical UUID')
        for value in (self.source_sha256, self.method_sha256):
            if type(value) is not str or (value != 'unknown' and not _HEX.fullmatch(value)):
                raise ValueError('Debug identity must be SHA-256 or unknown')

    @classmethod
    def from_environment(cls):
        directory = os.environ.get('ZENPTT_DEBUG_TRACE_DIRECTORY')
        if not directory:
            return None
        return cls(directory, os.environ.get('ZENPTT_DEBUG_RUN_ID') or str(uuid.uuid4()),
                   os.environ.get('ZENPTT_DEBUG_SOURCE_SHA256', 'unknown'),
                   os.environ.get('ZENPTT_DEBUG_METHOD_SHA256', 'unknown'))


def clock_domain(now_ms):
    from .elapsed import elapsed_ms
    if now_ms is not elapsed_ms:
        return 'controlled_ms'
    return 'boottime_ms' if sys.platform == 'linux' else 'tickcount64_ms'


def disabled_status():
    return dict(enabled=False, segment_id=None, attempted=0, written=0, dropped=0,
                rejected=0, errors=0, file_bytes=0, writer_alive=False, closed=True,
                complete=False, failure_code=None, last_data_ordinal=0)


def safe_cause(value):
    return value if type(value) is str and value in _CAUSES else 'other_local_error'


class DebugTrace:
    """One event-loop producer; writer owns encoding, disk and its own counters.

    Foreign-thread finalizers must schedule scalar facts onto the owning loop.
    No writer mutex is acquired on the media path. Deque operations are atomic
    on the supported CPython runtime; only this producer appends data records.
    """

    def __init__(self, config, *, at_ms, domain, role='client',
                 _thread_factory=threading.Thread, _open_file=None, _wait=None):
        self.config = config
        self.segment_id = str(uuid.uuid4())
        self.path = Path(config.directory) / self.segment_id / 'events.jsonl'
        self.domain = domain
        self._root_role = role
        self._producer_thread = threading.get_ident()
        self._queue = deque()
        self._deferred = deque()
        self._capture_lock = threading.Lock()
        self._deferred_scheduled = False
        self._streams = {1: role}
        self._stream_number = 1
        self._attempted = self._written = self._dropped = self._rejected = 0
        self._errors = self._bytes = 0
        self._failure = None
        self._warned = False
        self._foreign_thread = False
        self._closing = self._closed = self._ended = False
        self._last_at = at_ms
        self._open_file = _open_file or self._create_file
        self._wait = _wait
        self._thread = None
        self.emit('trace_start', 1, at_ms, source_sha256=config.source_sha256,
                  method_sha256=config.method_sha256, package_version='0.1.1', mode='debug')
        self.emit('trace_limits', 1, at_ms, queue_slots=MAX_QUEUE, record_bytes=MAX_RECORD_BYTES,
                  file_bytes=MAX_FILE_BYTES, streams=MAX_STREAMS, drain_ms=500)
        self.emit('stream_open', 1, at_ms, role=role)
        try:
            self._thread = _thread_factory(target=self._worker, daemon=True,
                                           name='zenptt-debug-writer')
            self._thread.start()
        except Exception:
            self._fail('writer_start')
            self._closed = True

    @property
    def enabled(self):
        return not self._closing and not self._failure and not self._foreign_thread

    def _fail(self, code):
        self._errors += 1
        if self._failure is None:
            self._failure = code
            # Logging belongs to the writer/close path, never a media producer.

    def _valid(self, event, values):
        if event not in _FIELDS or len(values) > 16:
            return False
        if event in _ACTIONS and 'action' not in values:
            return False
        allowed = _COMMON | frozenset(_FIELDS[event].split())
        if event in _ACTIONS:
            allowed |= {'action', 'cause'}
        allowed |= {'clock_valid'}
        if not values.keys() <= allowed:
            return False
        for key, value in values.items():
            if value is None:
                if key not in _NULLABLE:
                    return False
            elif key in _BOOLS:
                if type(value) is not bool:
                    return False
            elif key in _ALIASES:
                if type(value) is not str or not _ALIAS.fullmatch(value):
                    return False
            elif key == 'action':
                if type(value) is not str or value not in _ACTIONS[event].split():
                    return False
            elif key == 'cause':
                if type(value) is not str or value not in _CAUSES:
                    return False
            elif key in _ENUMS:
                if type(value) is not str or value not in _ENUMS[key]:
                    return False
            elif key in ('source_sha256', 'method_sha256'):
                if type(value) is not str or (value != 'unknown' and not _HEX.fullmatch(value)):
                    return False
            elif key == 'package_version':
                if value != '0.1.1':
                    return False
            elif type(value) is not int or not (-MAX_SAFE_INTEGER if key == 'offset_ms' else 0) <= value <= MAX_SAFE_INTEGER:
                return False
        return True

    def emit(self, event, stream, at_ms, **values):
        if threading.get_ident() != self._producer_thread:
            # A scalar flag is sufficient to invalidate the whole segment;
            # no foreign-thread counters or product references are retained.
            self._foreign_thread = True
            return
        if not self.enabled:
            return
        if not self._capture_lock.acquire(False):
            self._foreign_thread = True
            return
        try:
            self._capture(event, stream, at_ms, values)
        finally:
            self._capture_lock.release()

    def _capture(self, event, stream, at_ms, values):
        if (stream not in self._streams or type(at_ms) is not int
                or not 0 <= at_ms <= MAX_SAFE_INTEGER or not self._valid(event, values)):
            self._rejected += 1
            return
        if self._attempted >= MAX_SAFE_INTEGER - 1:
            self._fail('counter_limit')
            return
        self._attempted += 1
        self._last_at = at_ms
        if len(self._queue) + len(self._deferred) >= MAX_QUEUE:
            self._dropped += 1
            return
        # Only allowlisted immutable primitives survive the producer call.
        self._queue.append((self._attempted, stream, at_ms, event, tuple(values.items())))

    def post(self, loop, event, stream, at_ms, **values):
        """Bound foreign-thread scalar facts; schedule at most one loop callback."""
        if threading.get_ident() == self._producer_thread:
            self.emit(event, stream, at_ms, **values)
            return
        if not self.enabled:
            return
        if not self._capture_lock.acquire(False):
            self._foreign_thread = True
            return
        schedule = False
        try:
            if (type(stream) is not int or type(at_ms) is not int
                    or not 0 <= at_ms <= MAX_SAFE_INTEGER
                    or len(self._queue) + len(self._deferred) >= MAX_QUEUE
                    or not self._valid(event, values)):
                self._foreign_thread = True
                return
            self._deferred.append((event, stream, at_ms, tuple(values.items())))
            if not self._deferred_scheduled:
                self._deferred_scheduled = schedule = True
        finally:
            self._capture_lock.release()
        if schedule:
            try:
                loop.call_soon_threadsafe(self._drain_deferred)
            except Exception:
                self._foreign_thread = True

    def _drain_deferred(self):
        while True:
            if not self._capture_lock.acquire(False):
                self._foreign_thread = True
                return
            try:
                if not self._deferred:
                    self._deferred_scheduled = False
                    return
                event, stream, at_ms, values = self._deferred.popleft()
            finally:
                self._capture_lock.release()
            self.emit(event, stream, at_ms, **dict(values))

    def alias(self, kind, value):
        if not self.enabled:
            return None
        if kind not in ('incarnation', 'burst') or type(value) is not str:
            self._rejected += 1
            return None
        try:
            if str(uuid.UUID(value)) != value:
                raise ValueError
        except ValueError:
            self._rejected += 1
            return None
        return hashlib.sha256(f'{self.config.run_id}:{kind}:{value}'.encode('ascii')).hexdigest()[:32]

    def open_stream(self, role, at_ms):
        if not self.enabled:
            return None
        if (role not in ('client', 'supervisor') or len(self._streams) >= MAX_STREAMS
                or self._stream_number >= MAX_SAFE_INTEGER):
            self._fail('stream_limit')
            return None
        self._stream_number += 1
        stream = self._stream_number
        self._streams[stream] = role
        self.emit('stream_open', stream, at_ms, role=role)
        return stream

    def close_stream(self, stream, at_ms, *, pending_events=0, retained_frames=0):
        if stream in self._streams:
            self.emit('stream_close', stream, at_ms, cause='normal',
                      pending_events=pending_events, retained_frames=retained_frames)
            del self._streams[stream]

    def _create_file(self):
        base = Path(self.config.directory).resolve()
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        segment = base / self.segment_id
        segment.mkdir(mode=0o700)  # Exclusive segment: a collision never overwrites evidence.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(segment / 'events.jsonl', flags, 0o600)
        return os.fdopen(fd, 'wb')

    def _write(self, sink, record):
        ordinal, stream, at_ms, event, values = record
        body = dict(schema=1, run_id=self.config.run_id, segment_id=self.segment_id,
                    ordinal=ordinal, stream=stream, component='trace' if event.startswith('trace_')
                    else ('supervisor' if self._root_role == 'supervisor' and stream == 1 else 'client'),
                    clock_domain=self.domain, at_ms=at_ms, event=event, values=dict(values))
        data = (json.dumps(body, separators=(',', ':'), allow_nan=False) + '\n').encode('utf-8')
        if len(data) > MAX_RECORD_BYTES:
            self._fail('record_limit')
            return False
        if self._bytes + len(data) > MAX_FILE_BYTES:
            self._fail('file_limit')
            return False
        if sink.write(data) != len(data):
            raise OSError('Short debug trace write')
        self._bytes += len(data)
        self._written += 1
        return True

    def _worker(self):
        try:
            with self._open_file() as sink:
                last_flush = time.monotonic()
                since_flush = 0
                while True:
                    if self._queue:
                        if not self._write(sink, self._queue.popleft()):
                            break
                        since_flush += 1
                    elif self._closing:
                        if self._streams:
                            self._fail('streams_open')
                        end = dict(attempted=self._attempted, written=self._written,
                                   dropped=self._dropped, rejected=self._rejected,
                                   errors=self._errors, last_data_ordinal=self._attempted,
                                   open_streams=len(self._streams), cause='normal')
                        self._ended = self._write(sink, (self._attempted + 1, 1, self._last_at,
                                                        'trace_end', tuple(end.items())))
                        sink.flush()
                        break
                    else:
                        time.sleep(0.01)
                    if since_flush and (since_flush >= 256 or time.monotonic() - last_flush >= 0.1):
                        sink.flush()
                        since_flush = 0
                        last_flush = time.monotonic()
        except Exception:
            self._fail('sink_error')
        finally:
            self._queue.clear()
            self._closed = True
            self._warn_failure()

    def _warn_failure(self):
        if not self._warned and (self._failure or self._foreign_thread or self._dropped or self._rejected):
            self._warned = True
            try:
                logging.getLogger('zenptt.debug').warning('headless_trace_failed code=%s',
                    self._failure or ('foreign_thread' if self._foreign_thread else 'capture_loss'))
            except Exception:
                pass

    async def close(self, *, deadline=None):
        if not self._closing:
            self._drain_deferred()
            self.close_stream(1, self._last_at)
            self._closing = True
        if self._closed and (self._thread is None or not self._thread.is_alive()):
            return
        loop = asyncio.get_running_loop()
        limit = min(loop.time() + CLOSE_SECONDS, deadline) if deadline is not None else loop.time() + CLOSE_SECONDS
        try:
            if self._wait is not None:
                await self._wait()
            while self._thread is not None and self._thread.is_alive() and loop.time() < limit:
                await asyncio.sleep(min(0.005, max(0, limit - loop.time())))
        except asyncio.CancelledError:
            self._fail('close_cancelled')
            raise
        if self._thread is not None and self._thread.is_alive():
            self._fail('close_timeout')
        elif self._thread is not None:
            self._thread.join(0)

    def status(self):
        alive = self._thread is not None and self._thread.is_alive()
        return dict(enabled=self.enabled, segment_id=self.segment_id,
                    attempted=self._attempted, written=self._written, dropped=self._dropped,
                    rejected=self._rejected, errors=self._errors, file_bytes=self._bytes,
                    writer_alive=alive, closed=self._closed,
                    complete=(self._closing and self._closed and not alive and self._ended
                              and not (self._failure or self._foreign_thread or self._dropped or self._rejected)),
                    failure_code=self._failure or ('foreign_thread' if self._foreign_thread else
                                  'capture_loss' if self._dropped or self._rejected else None),
                    last_data_ordinal=self._attempted)


def report_trace_status(status):
    """Separately collected process output; a status is never a test verdict."""
    if status['segment_id'] is not None:
        try:
            print('headless_trace_status ' + json.dumps(status, separators=(',', ':')), flush=True)
        except Exception:
            # Missing external status invalidates evidence; preserve product failures.
            pass
