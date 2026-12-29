"""Exercise acceptance closure against disposable test-run directories."""

import hashlib
import json
from pathlib import Path
import runpy
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).resolve().parents[2] / 'scripts/close-acceptance.py'
COMMAND = runpy.run_path(str(SCRIPT))


class AcceptanceClosure(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        subprocess.run(['git', 'init', '-q'], cwd=self.root, check=True, timeout=15)
        (self.root / '.gitignore').write_text('/acceptance/artifacts/\n', encoding='utf-8')
        self.artifacts = self.root / 'acceptance/artifacts'
        self.manifest = self.root / 'version-close.json'
        self.build = 'b' * 64
        self.record = self.artifacts / 'accepted-versions' / f'1.2.3-{self.build}.json'

    def run_entry(self, name, *, disposition='retire', reason=None, **result):
        result_path = self.artifacts / name / 'result.json'
        result_path.parent.mkdir(parents=True)
        contents = json.dumps({'status': 'passed', 'selection': ['Web'], 'cases': {'one': 'passed'},
                               'summary': {'delay_p95_ms': 294.0}, **result}).encode()
        result_path.write_bytes(contents)
        (result_path.parent / 'original.pcm').write_bytes(b'raw observations')
        entry = {'directory': name, 'disposition': disposition,
                 'result_sha256': hashlib.sha256(contents).hexdigest()}
        if reason is not None:
            entry['reason'] = reason
        return entry

    def plan(self, *entries):
        self.manifest.write_text(json.dumps({'version': '1.2.3', 'build_sha256': self.build.upper(),
                                            'summary': 'Selected Web observations accepted.',
                                            'runs': entries}), encoding='utf-8')

    def close(self):
        return COMMAND['close_acceptance'](self.root, self.manifest)

    def test_command_saves_results_and_removes_only_reviewed_runs(self):
        retire = self.run_entry('local-tests/finished')
        retain = self.run_entry('web-gate/held', disposition='retain', reason='Open comparison')
        self.run_entry('local-tests/unlisted')
        retire['result_sha256'] = retire['result_sha256'].upper()
        self.plan(retire, retain)
        expected_bytes = sum(p.stat().st_size for p in (self.artifacts / retire['directory']).iterdir())
        scripts = self.root / 'scripts'
        scripts.mkdir()
        for name in (SCRIPT.name, 'build-inputs.py'):
            shutil.copyfile(SCRIPT.with_name(name), scripts / name)
        command = [sys.executable, '-B', scripts / SCRIPT.name, self.manifest]
        process = subprocess.run(command, cwd=self.root, text=True, capture_output=True, timeout=20)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertIn('Removed runs: 1', process.stdout)
        summary = json.loads(self.record.read_bytes())
        self.assertEqual(summary['runs'][0]['result']['summary'], {'delay_p95_ms': 294.0})
        self.assertEqual(summary['runs'][0]['result']['case_count'], 1)
        self.assertEqual(summary['cleanup']['removed'], [retire['directory']])
        self.assertEqual(summary['cleanup']['removed_file_bytes'], expected_bytes)
        self.assertFalse((self.artifacts / retire['directory']).exists())
        self.assertTrue((self.artifacts / retain['directory'] / 'original.pcm').exists())
        self.assertTrue((self.artifacts / 'local-tests/unlisted/result.json').exists())
        self.assertEqual(self.close(), (self.record, summary['cleanup']))

    def test_wrong_result_or_incomplete_run_leaves_all_runs_intact(self):
        first = self.run_entry('local-tests/finished')
        pending = self.run_entry('web-gate/pending', cleanup_status='pending')
        self.plan(first, {**pending, 'result_sha256': '2' * 64})
        with self.assertRaisesRegex(ValueError, 'result SHA-256 differs'):
            self.close()
        self.plan(first, pending)
        with self.assertRaisesRegex(ValueError, 'cleanup is incomplete'):
            self.close()
        self.assertFalse(self.record.exists())
        self.assertTrue((self.artifacts / first['directory']).exists())
        self.assertTrue((self.artifacts / pending['directory']).exists())

    def test_failed_run_requires_a_resolution(self):
        failed = self.run_entry('local-tests/failed', status='failed')
        self.plan(failed)
        with self.assertRaisesRegex(ValueError, 'requires a resolution'):
            self.close()
        self.plan({**failed, 'reason': 'Superseded harness setup failure; investigation closed'})
        self.close()
        self.assertEqual(json.loads(self.record.read_bytes())['runs'][0]['result']['status'], 'failed')

    def test_rejects_escaping_duplicated_and_overlapping_directories(self):
        target = self.run_entry('local-tests/saved')
        for entries in (({**target, 'directory': '../outside'},),
                        ({**target, 'directory': 'accepted-versions/saved'},),
                        (target, {**target, 'directory': 'LOCAL-TESTS/SAVED'}),
                        (target, {'directory': 'local-tests/saved/subrun', 'disposition': 'retain',
                                  'reason': 'Required original'})):
            with self.subTest(entries=entries):
                self.plan(*entries)
                with self.assertRaises(ValueError):
                    self.close()
        self.assertTrue((self.artifacts / target['directory']).exists())

    def test_rejects_tracked_content_and_redirected_entries(self):
        target = self.run_entry('local-tests/saved')
        self.plan(target)
        name = 'acceptance/artifacts/local-tests/saved/original.pcm'
        subprocess.run(['git', 'add', '-f', '--', name], cwd=self.root, check=True, timeout=15)
        with self.assertRaisesRegex(ValueError, 'untracked evidence'):
            self.close()
        subprocess.run(['git', 'rm', '--cached', '-f', '--', name], cwd=self.root, check=True,
                       capture_output=True, timeout=15)
        redirected = self.artifacts / target['directory'] / 'original.pcm'
        original_lstat = Path.lstat

        def with_redirect(path):
            info = original_lstat(path)
            if path == redirected:
                return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return info

        with patch.object(Path, 'lstat', with_redirect), self.assertRaisesRegex(ValueError, 'redirected path'):
            self.close()
        self.assertTrue(redirected.exists())
        self.assertFalse(self.record.exists())

    def test_summary_write_failure_leaves_run_in_place(self):
        target = self.run_entry('local-tests/saved')
        self.plan(target)
        with patch.dict(COMMAND['close_acceptance'].__globals__,
                        save_summary=Mock(side_effect=OSError('write failed'))):
            with self.assertRaisesRegex(OSError, 'write failed'):
                self.close()
        self.assertTrue((self.artifacts / target['directory']).exists())

    def test_resume_after_interrupted_removal_uses_same_manifest(self):
        first = self.run_entry('local-tests/first')
        second = self.run_entry('local-tests/second')
        self.plan(first, second)
        original = shutil.rmtree

        def interrupt(path):
            if path.name == 'second':
                (path / 'result.json').unlink()
                raise OSError('interrupted after staging')
            original(path)

        with patch.object(shutil, 'rmtree', side_effect=interrupt):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                self.close()
        staged = self.artifacts / 'disposable/acceptance' / f'1.2.3-{self.build}' / second['directory']
        self.assertTrue((staged / 'original.pcm').exists())
        self.assertEqual(json.loads(self.record.read_bytes())['cleanup']['status'], 'pending')
        manifest = self.manifest.read_bytes()
        self.plan(second)
        with self.assertRaisesRegex(ValueError, 'different manifest'):
            self.close()
        self.manifest.write_bytes(manifest)
        _, cleanup = self.close()
        self.assertEqual(cleanup['removed'], [first['directory'], second['directory']])
        self.assertFalse(staged.exists())

    def test_concurrent_closure_leaves_run_in_place(self):
        target = self.run_entry('local-tests/saved')
        self.plan(target)
        self.record.parent.mkdir(parents=True)
        with COMMAND['acceptance_lock'](self.record.parent / '.lock'):
            with self.assertRaises(OSError):
                self.close()
        self.assertTrue((self.artifacts / target['directory']).exists())


class DeployedDelivery(unittest.TestCase):
    pipeline = runpy.run_path(str(SCRIPT.with_name('delivery-pipeline.py')))

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        subprocess.run(['git', 'init', '-q'], cwd=self.root, check=True, timeout=15)
        (self.root / '.gitignore').write_text('/acceptance/artifacts/\n/dist/\n/server/releases/*.apk\n')
        self.artifacts = self.root / 'acceptance/artifacts'
        self.records = self.artifacts / 'accepted-versions'
        self.plan = self.root / 'close.json'
        git = ['git', '-C', str(self.root)]
        subprocess.run([*git, 'add', '.gitignore'], check=True, timeout=15)
        subprocess.run([*git, '-c', 'user.name=Test', '-c', 'user.email=test@example.test',
                        'commit', '-qm', 'Fixture sources'], check=True, timeout=15)
        self.commit = subprocess.check_output([*git, 'rev-parse', 'HEAD'], text=True, timeout=15).strip()
        mode, _, oid, name = subprocess.check_output(
            [*git, 'ls-tree', self.commit], text=True, timeout=15).split()
        self.content = {name: {'mode': mode, 'oid': oid}}

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding='utf-8')
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def candidate(self, name, version):
        folder = self.root / 'dist/candidates' / name
        package = folder / 'package'
        package.mkdir(parents=True)
        for item in self.pipeline['FILES']:
            (package / item).write_text(item + version)
        files = self.pipeline['package_files'](package)
        release = {'version_name': version, 'version_code': int(version[-1]) + 1, 'sha256': files['zenptt.apk']}
        self.write(
            folder / 'candidate.json',
            {
                'kind': 'candidate',
                'content': self.content,
                'directory': package.relative_to(self.root).as_posix(),
                'release': release,
                'source_sha256': 'b' * 64,
                'files': files,
            },
        )
        return files, release

    def fixture(self, index, version, candidate_name=None, *, unattended=False):
        job = f'202606011200{index:02d}-000000000001'
        candidate_name = candidate_name or job
        files, release = self.candidate(candidate_name, version)
        run = self.artifacts / 'releases' / job
        echo = self.artifacts / 'echo' / job
        if unattended:
            echo = echo / 'echo'
        endpoint = {'trusted_https', 'health', 'release', 'apk_hash', 'apk_range', 'web_content', 'wss_v5'}
        endpoints_sha = self.write(run / 'endpoints.json', dict.fromkeys(endpoint, True))
        self.write(
            run / 'installed.json',
            {
                'status': 'passed',
                'release': release,
                'installer_exit': 0,
                'files': files,
            },
        )
        self.write(
            run / 'local/result.json',
            {
                'head': self.commit,
                'status': 'passed',
                'source_sha256': 'b' * 64,
                'selection': ['Server', 'Headless', 'Android', 'Web', 'Infrastructure', 'Deployment'],
                'components': {n: {'status': 'passed', 'cases': 1}
                               for n in ('Server', 'Headless', 'Android', 'Web', 'Infrastructure', 'Deployment')},
            },
        )
        run_sha = self.write(
            run / 'result.json',
            {
                'status': 'deployed',
                'dispatch_attempted': True,
                'stage': 'public-endpoints',
                'candidate': str(self.root / 'dist/candidates' / candidate_name),
                'target': {'base_url': 'https://example.test', 'ssh': 'root@example.test',
                           'unit': 'zenptt-release-' + job, 'directory': '/opt/zenptt/.deliveries/' + job},
            },
        )
        echo_sha = self.write(
            echo / 'result.json',
            {
                'status': 'passed',
                'protocol': 'zenptt.v5',
                'mode': 'public-echo',
                'endpoint': 'wss://example.test/ws',
                'close_code': 1000,
                'reconnects': 0,
                'binding': {
                    'commit': self.commit,
                    'source_sha256': 'b' * 64,
                    'release_run_id': job,
                    'deployed_files': files,
                    'release_result_sha256': run_sha,
                    'endpoints_sha256': endpoints_sha,
                },
                'exchanges': [
                    {
                        'number': n,
                        'reply_burst_id': str(n),
                        'exact_decoded_match': True,
                        'reply_pcm_sha256': str(n) * 64,
                    }
                    for n in (1, 2)
                ],
            },
        )
        self.write(echo / 'verification.json', {'status': 'passed', 'exchanges': 2, 'result_sha256': echo_sha})
        spec = {'run_id': job, 'echo': echo.relative_to(self.artifacts).as_posix()}
        if unattended:
            base = echo.parent
            self.write(run / 'https-target.json', {'base_url': 'https://example.test'})
            paths = ['installed.json', 'endpoints.json', 'android/result.json', 'android/probe/result.json', 'diagnostics.json']
            mode = 'install-and-voice'
            hashes = {name: self.write(base / name, {'status': 'passed'}) for name in paths
                      if name != 'android/result.json'}
            hashes['android/result.json'] = self.write(base / 'android/result.json', {'status': 'passed', 'mode': mode})
            hashes.update({'echo/result.json': echo_sha,
                           'echo/verification.json': hashlib.sha256((echo / 'verification.json').read_bytes()).hexdigest()})
            manifest = self.root / 'dist/candidates' / candidate_name / 'candidate.json'
            spec['stand_acceptance_sha256'] = self.write(base / 'result.json', {
                'status': 'passed', 'run_id': job, 'source_commit': self.commit, 'endpoint': 'https://example.test',
                'candidate_sha256': hashlib.sha256(manifest.read_bytes()).hexdigest(), 'files': files,
                'evidence': hashes, 'official_result_sha256': run_sha, 'android_mode': mode,
            })
        self.write(
            self.plan,
            {
                'version': version,
                'build_sha256': self.pipeline['sha'](files),
                'summary': 'ECHO and timing passed',
                'delivery': spec,
                'runs': [
                    {
                        'directory': p.relative_to(self.artifacts).as_posix(),
                        'disposition': 'retire',
                        'result_sha256': digest,
                    }
                    for p, digest in ((run, run_sha), (echo, echo_sha))
                ],
            },
        )
        return job, files

    def close(self):
        return COMMAND['close_acceptance'](self.root, self.plan)

    def test_failed_registered_direct_run_preserves_log_and_verifies_cleanup(self):
        attempt = '20260601120001-000000000001'
        (self.artifacts / 'releases').mkdir(parents=True)
        COMMAND['register_attempt'](self.root, attempt, attempt)
        scratch = self.root / '.cache/recording-fixture.tmp'
        self.write(self.artifacts / 'releases' / attempt / 'external-scratch.json',
                   {scratch.relative_to(self.root).as_posix(): 'Recording fixture'})
        scratch.parent.mkdir()
        scratch.write_bytes(b'working copy')
        scripts = self.root / 'scripts'
        scripts.mkdir()
        for name in ('test-run.py', SCRIPT.name, 'build-inputs.py', 'run-bounded.py'):
            shutil.copyfile(SCRIPT.with_name(name), scripts / name)
        fixture = self.root / 'test_failure.py'
        fixture.write_text(
            'def test_recording(tmp_path):\n'
            '    (tmp_path / "audio.pcm").write_bytes(b"\\x00" * 640)\n'
            '    assert False, "intentional recording fixture failure"\n',
            encoding='utf-8',
        )
        command = [sys.executable, '-B', scripts / 'test-run.py', 'command',
                   '--attempt', attempt, 'pytest', '-q', fixture]
        process = subprocess.run(command, cwd=self.root, text=True, capture_output=True, timeout=30)
        self.assertEqual(process.returncode, 1, process.stdout + process.stderr)
        direct, = (self.artifacts / 'direct-tests').iterdir()
        result = (direct / 'result.json').read_bytes()
        log = (direct / 'command.log').read_bytes()
        self.assertEqual(json.loads(result)['cleanup_status'], 'pending')
        self.assertIn(b'intentional recording fixture failure', log)
        pcm, = (direct / 'pytest').glob('test_*0/audio.pcm')
        job, files = self.fixture(1, '1.0.1')
        self.assertEqual(attempt, job)
        deployment = self.artifacts / 'releases' / job
        self.write(deployment / 'stand-job.json',
                   json.loads((deployment / 'result.json').read_bytes())['target'])
        initial = json.loads(self.plan.read_bytes())
        self.plan.unlink()
        COMMAND['prepare_manifest'](self.root, self.plan, job, 'echo/' + job)
        plan = json.loads(self.plan.read_bytes())
        name = direct.relative_to(self.artifacts).as_posix()
        entry = next(run for run in plan['runs'] if run['directory'] == name)
        entry['reason'] = 'Intentional fixture failure, reviewed command log and result'
        self.assertEqual(entry['keep_files'], {
            'result.json': hashlib.sha256(result).hexdigest(),
            'command.log': hashlib.sha256(log).hexdigest(),
        })
        plan['delivery']['retain_stand'] = 'Use the fixture stand receipt for the deployment audit'
        plan['runs'][0].update(disposition='retain', reason='Stand receipt for the deployment audit')
        self.write(self.plan, {**plan, 'runs': initial['runs']})
        with self.assertRaisesRegex(ValueError, 'omits registered direct tests'):
            self.close()
        self.assertTrue(pcm.is_file())
        self.write(self.plan, plan)
        with self.assertRaisesRegex(ValueError, 'Registered scratch still exists: .cache/recording-fixture.tmp'):
            self.close()
        compact, = self.records.glob('release-*.json')
        self.assertEqual(json.loads(compact.read_bytes())['cleanup']['status'], 'pending')
        self.assertTrue(pcm.is_file())
        scratch.unlink()

        original = shutil.rmtree

        def leave_direct_run(path):
            if path.name != direct.name:
                original(path)

        with patch.object(shutil, 'rmtree', side_effect=leave_direct_run):
            with self.assertRaisesRegex(ValueError, 'Selected run still exists'):
                self.close()
        staged = self.artifacts / 'disposable/acceptance' / job / 'runs' / name
        evidence = self.records / 'evidence' / job / name
        self.assertEqual(json.loads(compact.read_bytes())['cleanup']['status'], 'pending')
        self.assertTrue((staged / pcm.relative_to(direct)).is_file())
        self.assertEqual((evidence / 'command.log').read_bytes(), log)

        _, cleanup = self.close()
        self.assertEqual(cleanup['status'], 'complete')
        self.assertFalse(direct.exists())
        self.assertFalse(staged.exists())
        self.assertEqual((evidence / 'result.json').read_bytes(), result)
        self.assertEqual((evidence / 'command.log').read_bytes(), log)
        package = json.loads(compact.read_bytes())['delivery']
        self.assertEqual(package['files'], files)
        self.pipeline['verify_retained'](self.root, package)

    def test_retain_one_version_retry_and_redeploy_identical_bytes(self):
        first, a = self.fixture(1, '1.0.1', unattended=True)
        draft = self.root / 'draft.json'
        original_spec = json.loads(self.plan.read_bytes())['delivery']
        COMMAND['prepare_manifest'](self.root, draft, first, original_spec['echo'])
        self.assertEqual(json.loads(draft.read_bytes())['delivery'], {**original_spec, 'source_commit': self.commit})
        probe = self.artifacts / 'echo' / first / 'android/probe/result.json'
        original = probe.read_bytes()
        self.write(probe, {'status': 'failed'})
        with self.assertRaisesRegex(ValueError, 'Automatic stand acceptance differs'):
            self.close()
        probe.write_bytes(original)
        android = probe.parents[1] / 'result.json'
        original = android.read_bytes()
        self.write(android, {'status': 'passed', 'mode': 'upgrade-and-voice'})
        with self.assertRaisesRegex(ValueError, 'Android admission mode differs'):
            self.close()
        android.write_bytes(original)
        path, cleanup = self.close()
        self.assertEqual(self.close(), (path, cleanup))
        duplicate, _ = self.fixture(2, '1.0.1')
        self.close()
        second, b = self.fixture(3, '1.0.2')
        self.close()
        third, _ = self.fixture(4, '1.0.3')
        # Exercise the documented draft -> review -> close path.
        self.plan.unlink()
        COMMAND['prepare_manifest'](self.root, self.plan, third, 'echo/' + third)
        plan = json.loads(self.plan.read_bytes())
        abandoned, _ = self.fixture(5, '1.0.4')
        failed_dir = self.artifacts / 'releases' / abandoned
        failed_hash = self.write(failed_dir / 'result.json', {'status': 'failed', 'dispatch_attempted': False})
        plan['runs'].append(
            {
                'directory': 'releases/' + abandoned,
                'result_sha256': failed_hash,
                'disposition': 'retire',
                'reason': 'Closed local fixture failure before dispatch',
            }
        )
        releases = self.root / 'server/releases'
        self.write(releases / 'release.json', {'version_code': 4, 'sha256': 'f' * 64})
        duplicate_apk = releases / 'zenptt-2.apk'
        duplicate_apk.write_text('zenptt.apk1.0.1')
        plan['delivery']['retire_published_apks'] = {duplicate_apk.name: a['zenptt.apk']}
        self.write(self.plan, plan)
        self.close()
        self.assertFalse(duplicate_apk.exists())
        dirs = self.root / 'dist/candidates'
        self.assertEqual({p.name for p in dirs.iterdir()}, {third})
        self.assertFalse((dirs / duplicate).exists() or (dirs / first).exists())
        self.assertEqual(len(list(self.records.glob('release-*.json'))), 3)
        for n in (third,):
            proof = json.loads((dirs / n / 'retained.json').read_bytes())
            self.assertEqual(self.pipeline['verify_retained'](self.root, proof['delivery']), dirs / n / 'package')
            self.assertFalse((self.artifacts / 'releases' / n).exists())
        self.fixture(6, '1.0.3', candidate_name='borrowed')
        self.close()
        self.assertTrue((dirs / 'borrowed/package/zenptt.apk').is_file())
        self.assertEqual(json.loads((self.records / '.current-delivery.json').read_bytes())['current'],
                         json.loads((dirs / third / 'retained.json').read_bytes())['delivery'])

    def test_failed_evidence_and_damaged_package_leave_current_and_runs_intact(self):
        first, a = self.fixture(1, '1.0.1')
        self.close()
        state = self.records / '.current-delivery.json'
        accepted = state.read_bytes()
        second, _ = self.fixture(2, '1.0.2')
        run = self.artifacts / 'releases' / second
        receipt = run / 'result.json'
        original = receipt.read_bytes()
        failed = json.loads(original)
        failed['status'] = 'failed'
        reviewed = self.plan.read_bytes()
        plan = json.loads(reviewed)
        plan['runs'][0].update(result_sha256=self.write(receipt, failed), reason='Failed attempt reviewed')
        self.write(self.plan, plan)
        with self.assertRaisesRegex(ValueError, 'Deployment evidence differs'):
            self.close()
        receipt.write_bytes(original)
        self.plan.write_bytes(reviewed)
        verification = self.artifacts / 'echo' / second / 'verification.json'
        good = verification.read_bytes()
        self.write(verification, {'status': 'failed'})
        with self.assertRaises(ValueError):
            self.close()
        verification.write_bytes(good)
        echo_receipt = verification.parent / 'result.json'
        echo_original = echo_receipt.read_bytes()
        echo = json.loads(echo_original)
        echo['binding']['commit'] = '0' * 40
        wrong_hash = self.write(echo_receipt, echo)
        self.write(verification, {**json.loads(good), 'result_sha256': wrong_hash})
        plan = json.loads(reviewed)
        plan['runs'][1]['result_sha256'] = wrong_hash
        self.write(self.plan, plan)
        with self.assertRaisesRegex(ValueError, 'bound to this deployment'):
            self.close()
        echo_receipt.write_bytes(echo_original)
        verification.write_bytes(good)
        self.plan.write_bytes(reviewed)
        candidate_path = self.root / 'dist/candidates' / first / 'candidate.json'
        candidate = json.loads(candidate_path.read_bytes())
        self.write(candidate_path, {**candidate, 'content': {}})
        with self.assertRaisesRegex(ValueError, 'Accepted source differs .* at .gitignore'):
            self.close()
        self.write(candidate_path, candidate)
        (self.root / 'dist/candidates' / first / 'package/zenptt.apk').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'hashes differ'):
            self.close()
        self.assertEqual(state.read_bytes(), accepted)
        self.assertTrue(receipt.is_file())
        self.assertTrue((self.root / 'dist/candidates' / first / 'package').is_dir())

    def test_binds_delivery_to_a_matching_commit_created_after_testing(self):
        tested_head = self.commit
        git = ['git', '-C', str(self.root)]
        source = self.root / '.gitignore'
        source.write_text(source.read_text() + '# Tested change\n')
        oid = subprocess.check_output([*git, 'hash-object', '.gitignore'], text=True, timeout=15).strip()
        self.content = {'.gitignore': {'mode': '100644', 'oid': oid}}
        job, _ = self.fixture(1, '1.0.1', candidate_name='prepared-matching-snapshot')
        manifest = json.loads(self.plan.read_bytes())
        tree = subprocess.check_output([*git, 'rev-parse', 'HEAD^{tree}'], text=True, timeout=15).strip()
        for revision, error in ((None, r'Accepted source differs .* at \.gitignore'),
                                (tested_head, r'Accepted source differs .* at \.gitignore'),
                                (tree, 'not a Git commit')):
            with self.subTest(revision=revision):
                if revision is not None:
                    manifest['delivery']['source_commit'] = revision
                self.write(self.plan, manifest)
                with self.assertRaisesRegex(ValueError, error):
                    self.close()
                self.assertFalse((self.records / '.current-delivery.json').exists())
                self.assertFalse((self.records / '.delivery-pending.json').exists())
                self.assertTrue((self.artifacts / 'releases' / job / 'result.json').is_file())
        subprocess.run([*git, 'add', '.gitignore'], check=True, timeout=15)
        subprocess.run([*git, '-c', 'user.name=Test', '-c', 'user.email=test@example.test',
                        'commit', '-qm', 'Commit tested sources'], check=True, timeout=15)
        commit = subprocess.check_output([*git, 'rev-parse', 'HEAD'], text=True, timeout=15).strip()
        manifest['delivery']['source_commit'] = commit
        self.write(self.plan, manifest)
        record, cleanup = self.close()
        self.assertEqual(self.close(), (record, cleanup))
        self.assertEqual(json.loads(record.read_bytes())['commit'], commit)
        self.assertEqual(json.loads(record.read_bytes())['tested_head'], tested_head)
        self.assertEqual(json.loads((self.records / '.current-delivery.json').read_bytes())['commit'], commit)

    def test_migrates_legacy_pair_without_retiring_packages(self):
        for name, version in (('baseline', '1.0.0'), ('current', '1.0.1')):
            files, _ = self.candidate(name, version)
            package = {'directory': f'dist/candidates/{name}/package', 'files': files}
            self.write(self.records / f'release-{version}.json',
                       {'delivery': package, 'commit': self.commit, 'accepted_at': version})
        previous = json.loads((self.records / 'release-1.0.0.json').read_bytes())['delivery']
        current = json.loads((self.records / 'release-1.0.1.json').read_bytes())['delivery']
        legacy = self.records / '.delivery-pair.json'
        self.write(legacy, {'current': current, 'previous': previous, 'run_id': 'job', 'target': 'example.test'})
        path = COMMAND['migrate_retention'](self.root)
        self.assertEqual(json.loads(path.read_bytes()),
                         {'current': current, 'run_id': 'job', 'target': 'example.test', 'commit': self.commit})
        self.assertFalse(legacy.exists())
        self.assertEqual(COMMAND['migrate_retention'](self.root), path)
        self.assertTrue((self.root / previous['directory']).is_dir())

    def test_resumes_retirement_after_raw_reports_are_gone(self):
        first, a = self.fixture(1, '1.0.1')
        self.close()
        failed = '20260601120001-abcd00000001'
        second = '20260601120002-000000000001'
        COMMAND['register_attempt'](self.root, failed, failed)
        prior = self.artifacts / 'releases' / failed
        failure = {'status': 'failed', 'error': 'Fixture build failed', 'dispatch_attempted': False,
                   'log': str(prior / 'build.log')}
        self.write(prior / 'result.json', failure)
        (prior / 'build.log').write_text('original failure')
        (prior / 'local').mkdir()
        (prior / 'local/web-gate-failure.zip').write_bytes(b'original archived observations')
        (prior / 'discard.tmp').write_bytes(b'temporary data')
        COMMAND['register_attempt'](self.root, failed, second)
        self.fixture(2, '1.0.2')
        accepted = self.artifacts / 'releases' / second
        self.write(accepted / 'stand-job.json', json.loads((accepted / 'result.json').read_bytes())['target'])
        self.write(accepted / 'https-target.json', {'base_url': 'https://example.test'})
        with self.assertRaisesRegex(ValueError, 'omits a registered release attempt'):
            self.close()
        self.plan.unlink()
        COMMAND['prepare_manifest'](self.root, self.plan, second, 'echo/' + second)
        plan = json.loads(self.plan.read_bytes())
        plan['runs'][-1]['reason'] = 'Build failure diagnosed and corrected in the second attempt'
        self.write(self.plan, plan)
        with self.assertRaisesRegex(ValueError, 'retire-stand'):
            self.close()
        services = {'containers': {'caddy': 'control'}, 'volumes': {'data': 'control'}}
        prepared = {'services': services, 'finalizer': {'service_result': 'success'}}
        stand = Mock(side_effect=[prepared, OSError('lost SSH reply'), {'status': 'removed', 'services': services}])
        key = 'SHA256:' + 'a' * 43
        ownership = accepted / 'buildkit/docker-ownership.json'
        digest = self.write(ownership, {
            'cwd': str(self.root), 'job': 'zenptt-cache-' + second, 'engine': 'fixture', 'tags': [],
            'buildkit': {'mode': 'shared', 'baseline': [],
                         'records': {'a' * 25: {'decision': 'unresolved'}}}})
        plan['runs'][0]['docker_owners'] = {'buildkit/docker-ownership.json': digest}
        self.write(self.plan, plan)
        with patch.dict(COMMAND['close_delivery'].__globals__, stand_request=stand):
            with self.assertRaisesRegex(ValueError, 'Unresolved or invalid BuildKit'):
                COMMAND['close_acceptance'](self.root, self.plan, stand_key=key)
        stand.assert_not_called()
        self.assertFalse((self.records / '.delivery-pending.json').exists())
        ownership.unlink()
        del plan['runs'][0]['docker_owners']
        self.write(self.plan, plan)
        with patch.dict(COMMAND['close_delivery'].__globals__, stand_request=stand):
            with self.assertRaisesRegex(OSError, 'lost SSH reply'):
                COMMAND['close_acceptance'](self.root, self.plan, stand_key=key)
        self.assertTrue((accepted / 'result.json').is_file())
        self.assertEqual(stand.call_args.args[2]['prepared'], prepared)
        remove = shutil.rmtree

        def interrupt(path):
            if path.name == first:
                (path / 'package/zenptt.apk').unlink()
                raise OSError('interrupted rotation')
            remove(path)

        with (
            patch.object(shutil, 'rmtree', side_effect=interrupt),
            patch.dict(COMMAND['close_delivery'].__globals__, stand_request=stand,
                       check_public_after_retirement=lambda root, work, records, run_id: work['receipt']['endpoints']),
            self.assertRaisesRegex(OSError, 'interrupted rotation'),
        ):
            COMMAND['close_acceptance'](self.root, self.plan, stand_key=key)
        self.assertEqual(stand.call_count, 3)
        self.assertFalse((self.artifacts / 'releases' / second).exists())
        staged = self.artifacts / 'disposable/acceptance' / second / f'candidates/{first}/package/server.env'
        original = staged.read_bytes()
        staged.write_bytes(b'!' * len(original))
        with self.assertRaisesRegex(ValueError, 'candidate contents changed'):
            self.close()
        staged.write_bytes(original)
        path, cleanup = self.close()
        self.assertEqual(cleanup['status'], 'complete')
        self.assertEqual(json.loads(path.read_bytes())['attempts'], [failed, second])
        selected = self.records / 'evidence' / second / 'releases' / failed
        self.assertEqual(json.loads((selected / 'result.json').read_bytes()), failure)
        self.assertEqual((selected / 'build.log').read_text(), 'original failure')
        self.assertEqual((selected / 'local/web-gate-failure.zip').read_bytes(), b'original archived observations')
        self.assertFalse((selected / 'discard.tmp').exists() or prior.exists())
        retained = json.loads((self.root / 'dist/candidates' / second / 'retained.json').read_bytes())
        self.pipeline['verify_retained'](self.root, retained['delivery'])
        self.assertEqual({p.name for p in (self.root / 'dist/candidates').iterdir()}, {second})
        self.assertFalse((self.records / '.delivery-pending.json').exists())


if __name__ == '__main__':
    unittest.main()
