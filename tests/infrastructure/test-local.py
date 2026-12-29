"""Exercise local exit status and receipts with controlled Gradle XML."""
import json
import os
from pathlib import Path
import runpy
import sys
import shutil
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest


driver = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'scripts/test-local.py'))


def test_release_web_image_protection(monkeypatch):
    lifecycle = runpy.run_path(str(driver['ROOT'] / 'scripts/test-run.py'))
    check = lifecycle['check_protected']
    web = lifecycle['WEB_BUILD_TAG']
    original = {'id': 'first', 'layers': ['base', 'first']}
    current = {'id': 'second', 'layers': ['base', 'second']}

    def owner(run, identity):
        return dict(cwd='checkout', engine='engine', job='zenptt-cache-' + run,
                    buildkit=dict(mode='shared', driver='docker', builder='desktop-linux',
                                  worker=['worker'], protected={web: identity}))

    first = owner('20261204010000-' + 'a' * 12, original)
    last = owner('20261204020000-' + 'b' * 12, current)
    pin = lifecycle['release_web_pin'](first)
    images = {web: current, pin: original}
    monkeypatch.setitem(check.__globals__, 'image_identity', lambda cwd, name: images[name])
    with pytest.raises(ValueError, match='Protected image ID'):
        check(first)
    proof = check(first, successor=last)
    assert proof == {'tag': pin, 'original': original, 'latest': current}
    images[pin] = dict(original, layers=list(reversed(original['layers'])))
    with pytest.raises(ValueError, match='Protected original image'):
        check(first, successor=last)
    images[pin] = original
    with pytest.raises(ValueError, match='Protected image ID'):
        check(first, successor=dict(last, engine='another engine'))
    images[web] = original
    with pytest.raises(ValueError, match='Protected image ID'):
        check(first, successor=last)
    assert check(first) is None  # A legacy, unchanged tag retains its original checks.
    first['buildkit']['web_pin'] = pin
    assert check(first)['original'] == original


def test_web_pin_retirement_rechecks_both_identities(monkeypatch):
    lifecycle = runpy.run_path(str(driver['ROOT'] / 'scripts/test-run.py'))
    retire = lifecycle['retire_web_pin']
    web = lifecycle['WEB_BUILD_TAG']
    original, latest = {'id': 'old', 'layers': ['a']}, {'id': 'new', 'layers': ['b']}
    state = dict(cwd='checkout', engine='engine', job='zenptt-cache-20261204010000-' + 'a' * 12,
                 buildkit=dict(mode='shared', driver='docker', protected={web: original}))
    tag = lifecycle['release_web_pin'](state)
    proof = dict(tag=tag, original=original, latest=latest)
    images = {tag: latest, web: latest}
    removals = []

    def docker(*args, cwd):
        if args == ('info', '--format', '{{.ID}}'):
            return SimpleNamespace(stdout='engine')
        assert args == ('image', 'rm', '--no-prune', tag)
        removals.append(images.pop(tag))

    monkeypatch.setitem(retire.__globals__, 'docker', docker)
    monkeypatch.setitem(retire.__globals__, 'image_identity', lambda cwd, name: images[name])
    monkeypatch.setitem(retire.__globals__, 'tagged_images', lambda cwd: images)
    with pytest.raises(ValueError, match='changed protection tag'):
        retire(state, proof)
    images[tag] = original
    images[web] = original
    with pytest.raises(ValueError, match='current owner'):
        retire(state, proof)
    images[web] = latest
    retire(state, proof)
    retire(state, proof)
    assert removals == [original] and images == {web: latest}


def test_release_web_seal_reserves_pin_before_docker_tag(tmp_path, monkeypatch):
    lifecycle = runpy.run_path(str(driver['ROOT'] / 'scripts/test-run.py'))
    seal = lifecycle['seal_cache']
    web = lifecycle['WEB_BUILD_TAG']
    owner = tmp_path / 'docker-ownership.json'
    state = dict(cwd='checkout', job='zenptt-cache-20261204010000-' + 'a' * 12, tags=[],
                 buildkit=dict(mode='shared', driver='docker', builder='desktop-linux', worker=['worker'],
                               protected={}, baseline=[], initial_refs=[]))
    frozen = {'id': 'frozen', 'layers': ['base']}
    images = {web: frozen}

    def tag(*args, cwd):
        stored = json.loads(owner.read_bytes())['buildkit']
        pin = stored['web_pin']
        assert args == ('image', 'tag', frozen['id'], pin) and stored['protected'][web] == frozen
        images[web] = {'id': 'later', 'layers': ['new']}
        images[pin] = frozen

    for name, impl in dict(load_ownership=lambda path: state, check_worker=lambda cwd, cache: None,
                           cache_records=lambda cwd, builder: {}, build_refs=lambda cwd, builder: [],
                           tagged_images=lambda cwd: images, image_identity=lambda cwd, name: images[name],
                           docker=tag).items():
        monkeypatch.setitem(seal.__globals__, name, impl)
    seal(owner, [web])
    assert images[state['buildkit']['web_pin']] == frozen


def test_missing_public_sender_role_is_rejected():
    validator = runpy.run_path(str(driver['ROOT'] / 'scripts/check-protocol-v5.py'))
    coverage = validator['read'](driver['ROOT'] / 'tests/protocol_v5/coverage.json')
    assignments = next(row['assignments'] for row in coverage if row['requirement'] == 'V5-34')
    validator['validate_public_send_roles'](assignments)
    without_android = [a for a in assignments if a['implementation'] != 'android']
    with pytest.raises(ValueError, match='android/sender'):
        validator['validate_public_send_roles'](without_android)


@pytest.fixture
def coverage_validation(monkeypatch):
    root = driver['ROOT']
    validator = runpy.run_path(str(root / 'scripts/check-protocol-v5.py'))
    validate = validator['validate']
    read = validator['read']
    coverage = read(root / 'tests/protocol_v5/coverage.json')
    monkeypatch.setitem(validate.__globals__, 'read', lambda path: coverage if path.name == 'coverage.json' else read(path))
    return {row['requirement']: row['assignments'] for row in coverage}, lambda: validate(root)


def test_wrong_platform_public_send_evidence_is_rejected(coverage_validation):
    assignments_by_id, validate = coverage_validation
    validate()
    assignments = assignments_by_id['V5-34']
    writer = next(a for a in assignments if a['case'] == 'writer_expiry' and a['implementation'] == 'server')
    for row in assignments:
        if row['implementation'] == 'android':
            row['resolved_nodes'] = writer['resolved_nodes']
    with pytest.raises(ValueError, match='android/sender'):
        validate()


@pytest.mark.parametrize('boundary', ['14999-True', '15000-True', '15001-False'])
def test_missing_headless_send_boundary_is_rejected(coverage_validation, boundary):
    assignments, validate = coverage_validation
    sender = next(a for a in assignments['V5-34'] if a['implementation'] == 'headless' and a['role'] == 'sender')
    sender['resolved_nodes'].remove(f'headless/tests/test_client.py::test_expiry_at_public_send_after_lock_wait[{boundary}]')
    with pytest.raises(ValueError, match='headless/sender'):
        validate()


@pytest.mark.parametrize('client', ['android', 'web', 'headless'])
@pytest.mark.parametrize('role', ['sender', 'receiver'])
def test_missing_heartbeat_rounding_role_is_rejected(coverage_validation, client, role):
    assignments, validate = coverage_validation
    roles = assignments['V5-56']
    roles.remove(next(a for a in roles if a['case'] == 'heartbeat_rounding'
                      and a['implementation'] == client and a['role'] == role))
    with pytest.raises(ValueError, match=f'{client}/{role}'):
        validate()


@pytest.mark.parametrize('scenario', ['complete', 'missing', 'skipped', 'empty', 'previous-run', 'duplicate', 'missing-class'])
def test_named_local_verdict(tmp_path, monkeypatch, scenario):
    main = driver['main']
    monkeypatch.setitem(driver['REUSE'], 'publish', lambda *args: None)
    monkeypatch.setitem(main.__globals__, 'ROOT', tmp_path)
    manifest = tmp_path / 'inventory.json'
    manifest.write_text(json.dumps({'nodes': ['Test::one', 'Test::two', 'Other::three'],
                                    'local_required_owners': {'Android': ['Test', 'Other'] if scenario == 'missing-class'
                                                              else ['Test']}}))
    monkeypatch.setitem(main.__globals__, 'DISCOVERY', manifest)
    monkeypatch.setitem(main.__globals__, 'snapshot', lambda: {'head': 'fixture', 'source_sha256': 'fixture'})
    monkeypatch.setattr(sys, 'argv', ['test-local', 'Android', '--pwsh', 'unused'])
    local = driver['LocalRun']
    monkeypatch.setattr(local, 'command', lambda *args: None)

    def fixture(run):
        # Both executions have identical test identities. Only their execution time differs.
        started = 1800000000
        suite = ET.Element('testsuite', timestamp='2027-01-15T08:00:00.123Z' if scenario != 'previous-run'
                           else '2027-01-15T07:59:00.123Z')
        names = {'complete': ['one', 'two'], 'missing': ['one'], 'empty': [],
                 'skipped': ['one', 'two'], 'previous-run': ['one', 'two'], 'duplicate': ['one', 'one'],
                 'missing-class': ['one', 'two']}
        for name in names[scenario]:
            case = ET.SubElement(suite, 'testcase', name=name, classname='Test')
            if name == 'two' and scenario == 'skipped':
                ET.SubElement(case, 'skipped')
        suite.set('tests', str(len(suite)))
        report = run.directory / 'TEST-Test.xml'
        ET.ElementTree(suite).write(report)
        os.utime(report, (started, started))
        run.cases.update(driver['junit_results']([report], {'Test::one', 'Test::two'}, 'gradle', started))

    monkeypatch.setattr(local, 'android', fixture)
    assert main() == (0 if scenario == 'complete' else 1)
    receipt = json.loads(next(tmp_path.rglob('result.json')).read_text('utf-8'))
    assert receipt['status'] == ('passed' if scenario == 'complete' else 'failed')
    assert len(receipt['cases']) == (2 if scenario in {'complete', 'missing-class'} else 0)
    if scenario == 'missing-class':
        assert receipt['components']['Android']['error'] == 'Missing local test owners: Other'


@pytest.mark.parametrize('scenario', ['complete', 'no-chrome', 'missing-case', 'failed-case', 'wrong-build'])
def test_full_run_requires_current_web_sessions(tmp_path, monkeypatch, scenario):
    main = driver['main']
    monkeypatch.setitem(main.__globals__, 'ROOT', tmp_path)
    monkeypatch.setitem(main.__globals__, 'snapshot', lambda: {'head': 'fixture', 'source_sha256': 'fixture'})
    manifest = tmp_path / 'inventory.json'
    driver['write_json'](manifest, {'nodes': [], 'local_required_owners': {}})
    monkeypatch.setitem(main.__globals__, 'DISCOVERY', manifest)
    monkeypatch.setattr(sys, 'argv', ['test-local', 'All', '--pwsh', 'unused', '--retain-evidence'])
    monkeypatch.setenv('ZENPTT_LOCAL_ANDROID', 'fixture')
    monkeypatch.setenv('ProgramFiles', str(tmp_path))
    for key in ('ZENPTT_LOCAL_CHROME_IMAGE', 'ZENPTT_LOCAL_CHROME_SECCOMP', 'ZENPTT_LOCAL_WINDOWS_CHROME'):
        monkeypatch.delenv(key, raising=False)
    if scenario != 'no-chrome':
        monkeypatch.setenv('ZENPTT_LOCAL_CHROME_IMAGE', 'fixture')
        monkeypatch.setenv('ZENPTT_LOCAL_CHROME_SECCOMP', 'fixture')

    local = driver['LocalRun']
    for component in ('server', 'headless', 'android', 'infrastructure', 'deployment'):
        monkeypatch.setattr(local, component, lambda self: None)
    monkeypatch.setitem(driver['REUSE'], 'publish', lambda *args: None)
    monkeypatch.setitem(driver['EVIDENCE'], 'vitest', lambda *args: {})
    monkeypatch.setitem(driver['EVIDENCE'], 'playwright', lambda *args: {})
    monkeypatch.setitem(driver['REUSE'], 'sha', lambda path: 'fixture')
    monkeypatch.setitem(driver['PUBLIC'], 'verify_local', lambda *args: None)
    cases = ('send:normal', 'receive:normal', 'receive:duplicate', 'send:disconnect',
             'receive:disconnect', 'receive:backlog')
    session_driver = Path('tests/local/sessions/local_sessions.py')
    (tmp_path / session_driver.parent).mkdir(parents=True)
    shutil.copyfile(driver['ROOT'] / session_driver, tmp_path / session_driver)
    artifacts = {'web/dist/index.html': 'fixture'}
    build = 'web:' + driver['hashlib'].sha256(driver['PUBLIC']['canonical'](artifacts)).hexdigest()

    def command(run, name, args, **kwargs):
        run.commands.append({'name': name})
        if name == 'web' and run.frozen_web is not None:
            assert '-IsolatedExport' in args
            export = run.directory / 'web-export'
            export.mkdir()
            (export / 'image-tag.txt').write_text('isolated-builder')
        if name == 'web-live-receive':
            build_report = run.directory / 'web-build'
            build_report.mkdir()
            built = artifacts
            if run.frozen_web is not None:
                assert kwargs['env']['ZENPTT_LOCAL_WEB_DIST'] == str(tmp_path / 'web/dist')
                built = {'isolated/dist/index.html': 'fresh timestamp'}
            driver['write_json'](build_report / 'result.json', {'artifacts': built})
            report = args[-1]
            report.mkdir()
            results = dict.fromkeys(cases, {'case_status': 'pass'})
            if scenario == 'missing-case':
                del results['receive:backlog']
            if scenario == 'failed-case':
                results['receive:backlog'] = {'case_status': 'fail'}
            driver['write_json'](report / 'result.json', dict(
                schema=2, implementation='web', source_sha256='fixture', cleaned=True, web_artifacts=artifacts,
                build='web:stale' if scenario == 'wrong-build' else build, cases=results))

    monkeypatch.setattr(local, 'command', command)
    assert main() == (0 if scenario == 'complete' else 1)
    receipt = json.loads(next((tmp_path / 'acceptance/artifacts/local-tests').glob('*/result.json')).read_bytes())
    web = receipt['components']['Web']
    if scenario == 'complete':
        assert web['status'] == 'passed'
        assert receipt['commands'][-1]['reports'] == {'web-client-sessions/result.json': 'fixture'}
        exact = local(tmp_path / 'frozen-check', 'unused', set())
        exact.directory.mkdir()
        exact.retain_evidence = True
        exact.frozen_web = artifacts
        exact.web(source_hash='fixture', require_sessions=True)
    else:
        assert web['status'] == 'failed'
        assert ('Chrome' if scenario == 'no-chrome' else 'complete passing report') in web['error']


reuse = driver['REUSE']


@pytest.mark.parametrize('fault', [None, 'below-floor', 'different-statements', 'different-version'])
def test_combined_server_coverage(tmp_path, fault):
    (tmp_path / 'source.py').write_text('example')
    def report(name, executed, missing, version='fixture'):
        path = tmp_path / name
        driver['write_json'](path, dict(meta=dict(branch_coverage=False, version=version), files={
            'source.py': dict(executed_lines=executed, missing_lines=missing, excluded_lines=[])}))
        return path
    local = report('local.json', [1], [2])
    remote = report('remote.json', [1] if fault == 'below-floor' else [2],
                    [3] if fault == 'different-statements' else [2] if fault == 'below-floor' else [1],
                    version='other' if fault == 'different-version' else 'fixture')
    if fault in ('different-statements', 'different-version'):
        with pytest.raises(ValueError):
            reuse['combine_coverage'](tmp_path, local, remote)
    else:
        expected = 50 if fault == 'below-floor' else 100
        assert reuse['combine_coverage'](tmp_path, local, remote)['percent'] == expected
