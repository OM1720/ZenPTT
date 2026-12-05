"""Controlled failures of the protocol discovery, local inputs and captured wire."""
import base64
import copy
from functools import partial
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


def module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / (name + '.py'))
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


E = module('build-inputs')
D = module('check-protocol-v5')
P = module('deployment-probes')


class EvidenceCases(unittest.TestCase):
    def test_current_discovery_rejects_missing_or_duplicate_nodes(self):
        D.validate_nodes(['fixture::case'], ['fixture::case'])
        for nodes in ([], ['fixture::case', 'fixture::case'], ['fixture::other']):
            with self.assertRaises(ValueError):
                D.validate_nodes(['fixture::case'], nodes)

    def test_trace(self):
        traces = json.loads((ROOT / 'tests/protocol_v5/traces.json').read_text())
        for case in (c for c in traces if c['id'].startswith('evidence_')):
            with self.subTest(case=case['id']):
                setup = case['setup']
                report = dict(discovery_sha256=setup['fixture_sha256'],
                              case_results={n: 'passed' for n in setup['required']})
                step = case['steps'][0]
                if 'nodes' in step:
                    report['case_results'] = {n: step.get('status', 'passed') for n in step['nodes']}
                if 'fixture_sha256' in step:
                    report['discovery_sha256'] = step['fixture_sha256']
                if case['id'] in ('evidence_identity', 'evidence_missing', 'evidence_skipped', 'evidence_wrong_fixture'):
                    check = partial(E.validate_case_results, setup['required'], report, setup['fixture_sha256'])
                elif case['id'] == 'evidence_wrong_source':
                    check = partial(self.validate_report, source_sha256=step['source_sha256'])
                elif case['id'] == 'evidence_v4_probe':
                    key = base64.b64encode(b'0123456789abcdef').decode()
                    accept = base64.b64encode(hashlib.sha1((key + P.GUID).encode()).digest()).decode()
                    response = ('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                                f'Sec-WebSocket-Accept: {accept}\r\nSec-WebSocket-Protocol: {step["protocol"]}\r\n\r\n').encode()
                    check = partial(P.validate_websocket, response, key)
                else:
                    # Exercise the same report admission used by deployed-target verification.
                    check = partial(self.validate_report, cleanup_status=step['cleanup_status'])
                if case['expect']['admitted']:
                    check()
                else:
                    with self.assertRaises(ValueError):
                        check()

    def validate_report(self, *, missing_discovery=False, **changes):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'source').write_text('source')
            (root / 'artifact').write_text('artifact')
            discovery = root / 'tests/protocol_v5/discovery.json'
            discovery.parent.mkdir(parents=True)
            discovery.write_text(json.dumps({'media_protocol': 'zenptt.v5',
                                             'local_required': {'server': ['fixture::case']}}))
            with patch.object(E, 'source_files', side_effect=lambda r: {
                    'source': E.digest(r / 'source')} | ({} if missing_discovery else {
                    'tests/protocol_v5/discovery.json': E.digest(discovery)})):
                directory = root / 'report'
                manifest = E.create(root, directory / 'inputs.json', ['artifact'])
                (directory / 'check.log').write_text('controlled')
                report = dict(schema=1, media_protocol='zenptt.v5', check_set='server', job_id='fixture',
                              discovery_sha256=E.digest(discovery), case_results={'fixture::case': 'passed'},
                              finished_at='fixture', status='passed', exit_code=0, cleanup_status='complete',
                              finalized=True, inputs_verified_after=True, execution_complete=True,
                              log_sha256=E.digest(directory / 'check.log'), method_sha256='b'*64,
                              environment_sha256='c'*64, **{k: manifest[k] for k in
                                  ('input_sha256', 'source_sha256', 'artifacts', 'local_only')})
                report.update(changes)
                (directory / 'result.json').write_text(json.dumps(report))
                E.validate_manifest(root, manifest)
                E.validate_completion(report, manifest, 'server')
                if 'tests/protocol_v5/discovery.json' not in manifest['sources']:
                    raise ValueError('Required V5 discovery is missing')
                E.validate_case_results(['fixture::case'], report, manifest['sources']['tests/protocol_v5/discovery.json'])

    def test_renamed_case_is_not_an_equivalent_pass(self):
        with self.assertRaisesRegex(ValueError, 'missing or renamed'):
            E.validate_case_results(['required'], {'discovery_sha256': 'a'*64,
                                    'case_results': {'renamed': 'passed'}}, 'a'*64)

    def test_old_protocol_missing_protocol_and_incomplete_phase_fail(self):
        for change in ({'media_protocol': 'zenptt.v4'}, {'media_protocol': None},
                       {'execution_complete': False}, {'finalized': False}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.validate_report(**change)

    def test_current_report_is_accepted(self):
        self.validate_report()

    def test_report_cannot_hide_missing_skipped_or_unexpected_cases(self):
        with self.assertRaisesRegex(ValueError, 'discovery is missing'):
            self.validate_report(missing_discovery=True)
        for results in ({}, {'renamed': 'passed'}, {'fixture::case': 'skipped'},
                        {'fixture::case': 'passed', 'unexpected': 'passed'}):
            with self.subTest(results=results), self.assertRaises(ValueError):
                self.validate_report(case_results=results)

    def test_missing_or_renamed_discovery_rejected(self):
        for nodes in ([], ['renamed'], ['required', 'required']):
            with self.assertRaises(ValueError):
                D.validate_nodes(['required'], nodes)

    def test_changed_source_and_fixture_reject_manifest(self):
        from unittest.mock import patch
        for name in ('source.py', 'fixture.json'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                for source in ('source.py', 'fixture.json', 'artifact'):
                    (root / source).write_text('original')
                with patch.object(E, 'source_files', side_effect=lambda r: {
                        n: E.digest(r / n) for n in ('source.py', 'fixture.json')}):
                    manifest = E.create(root, root / 'inputs.json', ['artifact'])
                    (root / name).write_text('changed')
                    with self.assertRaisesRegex(ValueError, 'Source inventory'):
                        E.validate_manifest(root, manifest)

    def test_apk_must_bind_all_packaged_v5_fixtures(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in E.APK_FIXTURES:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('{}')
            inputs = {n: E.digest(root / n) for n in E.APK_FIXTURES}
            with patch.object(E, 'source_files', return_value=inputs):
                path = root / 'apk.json'
                record = {'inputs': inputs, 'artifacts': {}}
                path.write_text(json.dumps(record))
                E.verify_apks(root, path)
                stale = copy.deepcopy(record)
                del stale['inputs'][E.APK_FIXTURES[0]]
                path.write_text(json.dumps(stale))
                with self.assertRaisesRegex(ValueError, 'inventory differs'):
                    E.verify_apks(root, path)
                path.write_text(json.dumps(record))
                (root / E.APK_FIXTURES[0]).write_text('changed')
                with self.assertRaisesRegex(ValueError, 'input changed'):
                    E.verify_apks(root, path)

class WireCaptureFixtures(unittest.TestCase):
    def test_original_binary_pong_and_failed_completion_are_retained(self):
        live = module('test-headless-live')
        with tempfile.TemporaryDirectory() as directory, patch.object(live, 'elapsed_ms', return_value=123):
            path = Path(directory)/'wire.jsonl'
            capture = live.WireCapture(path, {'job_id':'synthetic-fixture'})
            peer = capture.peer()
            capture.record(peer, 'send', b'\x00\xff')
            capture.record(peer, 'receive', '{"type":"pong","id":7}')
            capture.close(False)
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(rows[0]['raw'], 'AP8=')
            self.assertEqual(rows[1]['raw'], '{"type":"pong","id":7}')
            receipt = json.loads(path.with_suffix('.jsonl.receipt.json').read_bytes())
            self.assertFalse(receipt['execution_complete'])
            self.assertEqual(receipt['wire_sha256'], E.digest(path))
            with self.assertRaises(FileExistsError):
                live.WireCapture(path, {})

    def test_record_bound_fails_instead_of_dropping_originals(self):
        live = module('test-headless-live')
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(live, 'elapsed_ms', return_value=123)):
            capture = live.WireCapture(Path(directory)/'wire.jsonl', {}, record_limit=1)
            try:
                capture.record(capture.peer(), 'send', '{}')
                with self.assertRaisesRegex(ValueError, 'limit exceeded'):
                    capture.record(1, 'receive', '{}')
            finally:
                capture.close(False)


if __name__ == '__main__':
    unittest.main()
