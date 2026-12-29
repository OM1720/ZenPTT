"""Validate current discovery and requirement/disposition references, not a release gate."""
import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path


def sha(path):
    data = path.read_bytes()
    if path.suffix in {'.py', '.ps1', '.sh', '.kt', '.kts', '.gradle', '.ts', '.tsx', '.mjs', '.json', '.yaml', '.yml', '.toml', '.go', '.Dockerfile'}:
        data = data.replace(b'\r\n', b'\n')
    return hashlib.sha256(data).hexdigest()


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def validate_nodes(required, observed):
    if len(observed) != len(set(observed)) or not set(required) <= set(observed):
        raise ValueError('Required cases missing, renamed or duplicated')


def validate_dispositions(corpus, active):
    rows = read(corpus / 'test_disposition.json')['tests']
    sources = {row['node']: row['source'] for row in rows}
    if sources.keys() != active or len(sources) != len(rows):
        raise ValueError('Current test sources differ from discovery')
    for node, source in sources.items():
        path = Path(source)
        if path.is_absolute() or '..' in path.parts or not (corpus.parents[1] / path).is_file():
            raise ValueError('Missing or invalid test source: ' + node)
    return sources


def require_case_nodes(assignments, requirement, case, implementation, role, *required):
    observed = {node for a in assignments
                if (a['case'], a['implementation'], a['role']) == (case, implementation, role)
                for node in a['resolved_nodes']}
    missing = sorted(set(required) - observed)
    if missing:
        raise ValueError(f"{requirement} {case} lacks evidence for {implementation}/{role}: {', '.join(missing)}")


def validate_public_send_roles(assignments):
    require_case_nodes(assignments, 'V5-34', 'writer_expiry', 'server', 'server',
                       'server/tests/test_protocol_v5_delivery.py::test_trace[writer_expiry]')
    headless = 'headless/tests/test_client.py::test_expiry_at_public_send_after_lock_wait'
    require_case_nodes(assignments, 'V5-34', 'lifetime', 'headless', 'sender',
                       f'{headless}[14999-True]', f'{headless}[15000-True]', f'{headless}[15001-False]')
    require_case_nodes(assignments, 'V5-34', 'lifetime', 'android', 'sender',
                       'app.zenptt.ZenWebSocketClientTest::expiryIsCheckedAfterQueueCallbacksAtInclusivePublicSendBoundary')
    require_case_nodes(assignments, 'V5-34', 'lifetime', 'web', 'sender',
                       'web/src/ZenPttClient.test.ts::v5 browser coordinator > rechecks expiry after synchronous pressure callbacks before public media send')


def validate_heartbeat_rounding_roles(assignments):
    tests = {
        'android': 'app.zenptt.ProtocolV5ClockAndCustodyTest::heartbeatRounding',
        'headless': 'headless/tests/test_client.py::test_heartbeat_rounding',
        'web': 'web/src/protocolV5State.test.ts::heartbeat_rounding',
    }
    for implementation, node in tests.items():
        for role in ('sender', 'receiver'):
            require_case_nodes(assignments, 'V5-56', 'heartbeat_rounding', implementation, role, node)


def validate(root, *, android_only=False):
    corpus = root / 'tests/protocol_v5'
    discovery = read(corpus / 'discovery.json')
    nodes = discovery['nodes']
    validate_nodes(nodes, nodes)
    def selected(name):
        return not android_only or name.startswith(('android/', 'tests/protocol_v5/')) or name in {
            'scripts/check-protocol-v5.py', 'scripts/local-test-evidence.py', 'scripts/test-local.py',
            'scripts/test-local.ps1', 'scripts/test-local-jvm.gradle', 'scripts/test-android-instrumentation.ps1',
                'scripts/test-run.py', 'scripts/run-bounded.py',
            'scripts/test-icon-assets.ps1', 'tests/infrastructure/test-android-instrumentation-gate.ps1',
            'tests/local/sessions/local_sessions.py', 'tests/local/sessions/android_driver.py',
            'tests/local/sessions/android_audio.py', 'tests/local/sessions/android_review.py',
            'tests/local/sessions/android_timing.py',
            'tests/local/sessions/android_followup.py', 'tests/local/sessions/android_service_checks.py',
            'tests/local/sessions/full_job.py',
        }

    recorded = {name: expected for name, expected in discovery['inputs'].items() if selected(name)}
    for name, expected in recorded.items():
        if not (root / name).is_file() or sha(root / name) != expected:
            raise ValueError('Discovery input changed; recollect affected suite: ' + name)
    # Enumerate current sources too: an added case/file cannot disappear from the ledger.
    current = {name for name in input_files(root) if selected(name)}
    if current != set(recorded):
        raise ValueError('Discovery source inventory changed')
    coverage = read(corpus / 'coverage.json')
    if [r['requirement'] for r in coverage] != [f'V5-{n:02}' for n in range(1, 68)]:
        raise ValueError('Incomplete normative requirement index')
    cases = defaultdict(set)
    for filename in ('controls.json', 'binary.json', 'binary_boundaries.json', 'traces.json'):
        for case in read(corpus / filename):
            for requirement in case.get('requirements', ['V5-04'] if filename == 'binary_boundaries.json' else []):
                cases[requirement].add(case['id'])
    for row in coverage:
        if row['requirement'] == 'V5-34':
            validate_public_send_roles(row['assignments'])
        if row['requirement'] == 'V5-56':
            validate_heartbeat_rounding_roles(row['assignments'])
        if not row['assignments']:
            raise ValueError('Requirement has no assignments')
        if set(row['cases']) != cases[row['requirement']] or {a['case'] for a in row['assignments']} != set(row['cases']):
            raise ValueError('Requirement cases differ from independent corpus')
        for assignment in row['assignments']:
            validate_nodes(assignment['resolved_nodes'], nodes)
            if not assignment['resolved_nodes']:
                raise ValueError('Unresolved requirement case')
    sources = validate_dispositions(corpus, set(nodes))
    expected_local = {
        'server': [n for n in nodes if n.startswith('server/tests/')],
        'headless': [n for n in nodes if n.startswith((
            'headless/tests/', 'examples/qrz_bot/tests/',
            'scripts/test-headless-audio.py::', 'scripts/test-headless-signal.py::'))],
        'web': [n for n in nodes if n.startswith('web/') and not n.startswith('web/tests/timing/')],
        'android-jvm': [n for n in nodes if sources[n].startswith((
            'android/app/src/test/', 'android/headset/src/test/'))],
        'android-instrumentation': [n for n in nodes
                                    if sources[n].startswith('android/app/src/androidTest/')
                                    and not n.startswith('app.zenptt.DiagnosticsSnapshotTest::')],
    }
    if discovery['local_required'] != expected_local:
        raise ValueError('Local required cases differ from current discovery')
    import runpy
    helper = runpy.run_path(str(root / 'scripts/local-test-evidence.py'))
    if (discovery.get('local_linux_codecs') != helper['CODECS']['GROUPS']
            or discovery.get('local_linux_server') != [helper['LINUX_SERVER']]
            or discovery.get('local_linux_headless') != helper['LINUX_HEADLESS']
            or discovery.get('local_linux_image_process') != helper['CODECS']['PROCESS_NODES']
            or not set(helper['CODECS']['PROCESS_NODES']) <= set(discovery['local_required']['headless'])
            or not helper['MANAGED_EXCLUSIONS'] <= set(nodes)):
        raise ValueError('Conditional Linux codec cases differ from reviewed observations')
    return discovery


def input_files(root):
    """Only test/discovery inputs; full source identity remains the delivery owner's duty."""
    patterns = (
        'server/tests/*.py', 'headless/tests/*.py', 'headless/tests/fixtures/*.mp3', 'examples/qrz_bot/tests/*.py',
        'tests/infrastructure/*', 'tests/deployment/**/*', 'tests/protocol_v5/test_*.py',
        'tests/protocol_v5/reader.py', 'tests/protocol_v5/*.json',
        'web/src/**/*.test.ts', 'web/tests/**/*.ts', 'web/tests/**/*.mjs', 'web/tests/echo-peer.py',
        'web/compose.test.yaml', 'web/fixtures/**/*',
        'web/*config.ts', 'web/package*.json', 'android/*/src/test/**/*.kt',
        'android/app/src/androidTest/**/*.kt', 'android/*.kts', 'android/*/*.kts',
        'scripts/test-*', 'scripts/headless-*.py',
        'scripts/run-bounded.py', 'scripts/build-web.ps1',
        'scripts/check-protocol-v5.py', 'scripts/build-inputs.py',
        'scripts/deployment-probes.py', 'scripts/check-deployment.py',
        'scripts/read-android-detailed-trace.py',
        'scripts/inspect-deployment.py', 'scripts/install-stand-delivery.py', 'scripts/release-to-stand.py',
        'scripts/supervise-release.ps1', 'scripts/accept-installed-stand.py', 'scripts/stand-echo.py',
        'scripts/delivery-pipeline.py', 'scripts/close-acceptance.py', 'tests/conftest.py', 'android/gradle.properties',
        'server/pyproject.toml', 'headless/pyproject.toml',
        'scripts/local-test-evidence.py', 'headless/compose.test.yaml',
        'tests/local/**/*', 'tests/android_release_opus.mjs',
    )
    excluded = {'coverage.json', 'test_disposition.json', 'discovery.json'}
    files = {p.relative_to(root).as_posix(): p for pattern in patterns for p in root.glob(pattern)
             if p.is_file() and p.name not in excluded
             and '__pycache__' not in p.parts}
    return sorted(files)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--android-only', action='store_true')
    args = parser.parse_args()
    inventory = validate(args.root, android_only=args.android_only)
    print(f"V5 discovery/disposition references verified: {len(inventory['nodes'])} nodes")
