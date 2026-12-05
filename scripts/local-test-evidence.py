"""Admit reviewed deterministic checks from original local framework reports."""

import hashlib
import importlib.metadata
import json
from pathlib import Path
import re
import runpy
import sys
from xml.etree import ElementTree

CODECS = runpy.run_path(str(Path(__file__).with_name('test-linux-codecs.py')))

ANDROID = {
    'app': """ProtocolV5WireTest ProtocolV5StateTest ProtocolV5ClockAndCustodyTest
        ProtocolV5FixtureReaderTest AudioFrameCodecTest ControlProtocolContractTest ReliableAudioStateTest
        OutgoingTransmissionStateTest PttSessionTest PlaybackQueueStateTest PlaybackDrainTest
        ZenWebSocketClientTest ChannelViewModelTest ProtocolV5IntegrationBoundaryTest
        ProtocolV5OperationBoundaryTest DetailedTraceTest DiagnosticSessionTest V5CaptureTraceTest
        LinkMetricsLifecycleTest ServerDraftInvalidationTest AccessiblePttTest HaloVisualSpecTest
        AppUpdateCoordinatorTest AudioPowerSaveStateTest QueuedCueScheduleTest AudioIndicatorTest
        AudioFramePacerTest CaptureInputRouteTest CueObservationTest DiagnosticsTest FrequencyHistoryTest InputValidatorTest
        ReconnectPolicyTest ConnectionBehaviorTest AppUpdateClientTest ServerHealthClientTest
        ChannelViewModelConcurrencyTest WebSocketSocketPolicyTest""".split(),
    'headset': 'ButtonInputTest ButtonLearningTest HeadsetSettingsTest SetupCommandTest SetupSearchTest'.split(),
}

OWNERS = {
    'server': tuple('server/tests/test_' + name + '.py' for name in (
        'protocol_v5_wire', 'settings_contract', 'protocol_v5_state', 'protocol_v5_session',
        'protocol_v5_delivery', 'listener_delivery', 'session_races', 'domain', 'outbound_controlled',
        'protocol', 'v5_fixture_reader', 'settings', 'rate_limiter', 'media_timing', 'echo', 'dispatch_transport',
        'run', 'diagnostic_storage', 'http_edges', 'releases', 'admission', 'diagnostics', 'outbound',
        'websocket', 'protocol_contract')),
    'headless': tuple('headless/tests/test_' + name + '.py' for name in (
        'protocol_v5_wire', 'protocol_limits', 'protocol', 'assembler', 'outgoing', 'client_atoms',
        'client', 'memory', 'v5_fixture_reader', 'v5_applications', 'echo_handler', 'echo_supervisor',
        'v5_gate_helpers', 'debug_trace', 'fixture_contracts', 'signals', 'diagnostics', 'live_acceptance',
        'bot', 'bot_session', 'audio')) + ('examples/qrz_bot/tests/test_qrz_bot.py',),
    'android-jvm': tuple('app.zenptt.' + ('headset.' if module == 'headset' else '') + cls
                         for module, classes in ANDROID.items() for cls in classes),
}
# Mixed modules keep these individual observations in the local Linux container.
LINUX_SERVER = 'server/tests/test_outbound.py::test_blocked_send_closes_socket_for_resume'
LINUX_START = 'headless/tests/test_bot.py::test_runner_stop_interrupts_a_blocked_start_within_shared_budget'
LINUX_HEADLESS = sorted([LINUX_START, *('headless/tests/' + n for n in (
    'test_bot.py::test_stop_cancels_start_while_client_cleanup_runs',
    'test_bot.py::test_stop_deadline_is_fixed_and_worker_stop_race_is_normal',
    'test_bot.py::test_repeated_stop_does_not_cancel_child_cleanup_again',
    'test_bot.py::test_stuck_session_handler_fails_runner_and_starts_shutdown_once',
    'test_bot.py::test_process_watchdog_timer_is_started_once_and_can_be_cancelled',
    'test_bot.py::test_watchdog_signal_reentry_during_timer_creation_does_not_rearm',
    'test_bot_session.py::test_watchdog_cancel_before_start_permanently_disarms_it',
    'test_client.py::test_payload_mismatch_requires_manual_reconnect_but_keeps_downlink',
    'test_v5_applications.py::test_cleanup_timeout_stops_supervision_and_arms_watchdog',
    'test_v5_applications.py::test_host_and_sibling_survive_session_failure')),
    *('headless/tests/test_fixture_contracts.py::test_marker_wait_records_only_actual_expiration[' + outcome + ']'
      for outcome in ('eof', 'marker', 'timeout'))])
MANAGED_EXCLUSIONS = {LINUX_SERVER, *LINUX_HEADLESS}.union(*CODECS['GROUPS'].values())
COMPONENTS = {'server': 'Server', 'headless': 'Headless', 'android-jvm': 'Android'}
DEPENDENCIES = {
    'server': ('pytest', 'pytest-asyncio', 'fastapi', 'starlette', 'pydantic', 'pydantic-core', 'pydantic-settings',
               'anyio', 'httpx', 'httpcore', 'uvicorn'),
    'headless': ('pytest', 'pytest-asyncio', 'websockets', 'httpx', 'httpcore', 'anyio'),
}


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def versions(stage):
    return {name: importlib.metadata.version(name) for name in DEPENDENCIES[stage]}


def codec_results(root, directory, group, reader, *, replay=False):
    required = set(CODECS['GROUPS'][group])
    CODECS['validate'](group, reader['read_json'](directory / (group + '-identity.json')))
    if group == 'ffmpeg':
        return reader['merge']([reader['junit'](directory / 'linux-ffmpeg.xml', required, 'pytest')], required)
    log = directory / 'linux-opus.log'
    cases = reader['merge']([reader['native_log'](log, required)], required)
    prefix = 'V5_NATIVE_RESULT '
    records = [json.loads(s[len(prefix):]) for s in log.read_text(encoding='utf8').splitlines()
               if s.startswith(prefix)]
    base = directory / 'linux-opus'
    files = {p.relative_to(base).as_posix(): sha(p) for p in base.rglob('*') if p.is_file()}
    expected = {p.removeprefix('linux-opus/') for p in CODECS['FILES'] if p.startswith('linux-opus/')}
    if len(records) != 1 or set(files) != expected or records[0]['originals'] != files:
        raise ValueError('Local native completion and retained PCM originals differ')
    if sha(base / 'qrz-positive/reference.pcm') != sha(root / 'examples/qrz_bot/assets/QRZ.pcm'):
        raise ValueError('Local QRZ reference differs from the frozen asset')
    traces = runpy.run_path(str(root / 'tests/local/observations/assess-runtime-traces.py'))
    process = directory / 'linux-process.log'
    original = directory / 'linux-process/shutdown.jsonl'
    nodes = set(CODECS['PROCESS_NODES'])
    cases.update(reader['merge']([reader['native_log'](process, nodes)], nodes))
    process_records = [json.loads(s[len(prefix):]) for s in process.read_text(encoding='utf8').splitlines()
                       if s.startswith(prefix)]
    if len(process_records) != 1 or process_records[0].get('originals') != {'shutdown.jsonl': sha(original)}:
        raise ValueError('Linux process transcript differs from its native completion')
    traces['shutdown'](original.read_bytes(), json.loads)
    if replay:
        traces['native_pcm'](base, reader['read_json'])
    return cases


def local_server_coverage(root, directory):
    return combine_coverage(root, directory / 'server-coverage.json', directory / 'linux-server-coverage.json')


def combine_coverage(root, local_path, linux_path):
    """Union line observations only after equal source and statement inventories."""
    def files(path):
        data = json.loads(Path(path).read_bytes())
        if data['meta'].get('branch_coverage'):
            raise ValueError('Line-only server coverage required')
        return data, {name.replace('\\', '/'): row for name, row in data['files'].items()}

    local, local_files = files(local_path)
    linux, linux_files = files(linux_path)
    if set(local_files) != set(linux_files) or local['meta']['version'] != linux['meta']['version']:
        raise ValueError('Coverage methods or source inventories differ')
    covered = statements = 0
    for name, row in linux_files.items():
        path = (Path(root) / name).resolve()
        if not path.is_relative_to(Path(root).resolve()) or not path.is_file():
            raise ValueError('Coverage path escaped source inventory')
        other = local_files[name]
        executed = set(row['executed_lines'])
        all_lines = executed | set(row['missing_lines'])
        if (all_lines != set(other['executed_lines']) | set(other['missing_lines'])
                or row['excluded_lines'] != other['excluded_lines']):
            raise ValueError('Coverage statement inventory differs: ' + name)
        covered += len(executed | set(other['executed_lines']))
        statements += len(all_lines)
    if not statements:
        raise ValueError('Empty server coverage statement inventory')
    return dict(covered_lines=covered, statements=statements, percent=100 * covered / statements,
                local_sha256=sha(local_path), linux_sha256=sha(linux_path))
