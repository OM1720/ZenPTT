"""Project actual framework reports onto the frozen v5 case inventory.

This module never executes tests and never infers a pass from discovery or a
process exit. Callers retain the original reports and execution receipts.
"""
import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import runpy
import xml.etree.ElementTree as ET
import zipfile

PROTOCOL = 'zenptt.v5'
DISCOVERY = 'tests/protocol_v5/discovery.json'
CASE_SETS = {'server', 'headless', 'web', 'android-jvm', 'android-instrumentation'}


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_json(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate JSON key: ' + key)
            result[key] = value
        return result
    return json.loads(Path(path).read_text(encoding='utf-8-sig'), object_pairs_hook=unique)


def inventory(workspace, manifest, stage):
    path = Path(workspace) / DISCOVERY
    if manifest.get('media_protocol') != PROTOCOL:
        raise ValueError('New execution requires zenptt.v5')
    digest = sha(path)
    if manifest.get('sources', {}).get(DISCOVERY) != digest:
        raise ValueError('Discovery is absent from or differs from frozen source')
    data = read_json(path)
    if data.get('media_protocol') != PROTOCOL:
        raise ValueError('Discovery protocol differs')
    nodes = data['local_required'][stage]
    if not isinstance(nodes, list) or len(nodes) != len(set(nodes)):
        raise ValueError('Discovery contains duplicate or invalid nodes')
    if stage in CASE_SETS and not nodes:
        raise ValueError('Required discovery inventory is empty')
    return digest, set(nodes)


def resolve(observed, required):
    matches = [node for node in required
               if node == observed or node.endswith('/' + observed)
               or (observed.startswith('::') and node.endswith(observed))]
    if len(matches) != 1:
        raise ValueError('Unrecognized or ambiguous observed node: ' + observed)
    return matches[0]


def add(result, node, status):
    if node in result:
        raise ValueError('Duplicate execution node: ' + node)
    if status != 'passed':
        raise ValueError('Nonpassing execution node: ' + node + ': ' + str(status))
    result[node] = status


def junit(path, required, kind):
    result = {}
    root = ET.parse(path).getroot()
    for case in root.iter('testcase'):
        if any(case.find(name) is not None for name in ('failure', 'error', 'skipped')):
            raise ValueError('JUnit failed/skipped case')
        name, classname = case.attrib['name'], case.attrib.get('classname', '')
        if kind == 'gradle':
            observed = classname + '::' + name
        elif kind == 'pytest':
            # pytest rootdir may omit a component prefix; require a unique match.
            parts = classname.split('.')
            boundary = next((i for i, part in enumerate(parts) if part[:1].isupper()), len(parts))
            observed = '/'.join(parts[:boundary]) + '.py'
            observed += ''.join('::' + part for part in parts[boundary:]) + '::' + name
            if not classname:
                observed = '::' + name
        else:
            raise ValueError('Unknown JUnit dialect')
        add(result, resolve(observed, required), 'passed')
    for suite in root.iter('testsuite'):
        if any(int(suite.attrib.get(key, '0')) for key in ('failures', 'errors', 'skipped')):
            raise ValueError('JUnit suite reports failures/skips')
        if int(suite.attrib.get('tests', '-1')) != len(list(suite.iter('testcase'))):
            raise ValueError('JUnit suite count differs')
    if not result:
        raise ValueError('Empty JUnit execution report')
    return result


def vitest(path, required):
    data = read_json(path)
    if data.get('success') is not True or any(data.get(key, 0) for key in
            ('numFailedTests', 'numPendingTests', 'numTodoTests', 'numFailedTestSuites')):
        raise ValueError('Vitest report is not wholly successful')
    result = {}
    for suite in data['testResults']:
        filename = suite['name'].replace('\\', '/')
        suffix = filename.split('/web/', 1)[-1]
        if suffix.startswith('/app/'):
            suffix = suffix.removeprefix('/app/')
        for case in suite['assertionResults']:
            title = ' > '.join([*case.get('ancestorTitles', []), case['title']])
            add(result, resolve('web/' + suffix + '::' + title, required), case['status'])
    if len(result) != data['numTotalTests'] or not result:
        raise ValueError('Vitest count differs or is empty')
    return result


def playwright(path, required):
    data = read_json(path)
    stats = data['stats']
    if data.get('errors') or any(stats[key] for key in ('unexpected', 'flaky', 'skipped')):
        raise ValueError('Playwright errors/flakes/skips')
    result = {}
    def walk(suite):
        for spec in suite.get('specs', []):
            for case in spec['tests']:
                runs = case['results']
                if (spec.get('ok') is not True or case.get('status') != 'expected'
                        or case.get('expectedStatus') != 'passed' or len(runs) != 1
                        or runs[0].get('status') != 'passed' or runs[0].get('retry', 0) != 0):
                    raise ValueError('Playwright case is not one completed passing execution')
                filename = spec['file'].replace('\\', '/')
                # Config-specific report file paths are relative to testDir.
                base = 'restart' if case['projectName'] == 'restart' else 'browser'
                if filename.startswith(base + '/'):
                    filename = 'tests/' + filename
                elif not filename.startswith('tests/'):
                    filename = 'tests/' + base + '/' + filename
                node = 'web/' + filename + '::' + case['projectName'] + '::' + spec['title']
                add(result, resolve(node, required), 'passed')
        for child in suite.get('suites', []):
            walk(child)
    for suite in data['suites']:
        walk(suite)
    if not result or len(result) != stats['expected']:
        raise ValueError('Playwright count differs or is empty')
    return result


def instrumentation(path, required):
    output = Path(path).read_text(encoding='utf-8')
    counts = re.findall(r'(?m)^OK \((\d+) tests?\s*\)', output)
    if (len(counts) != 1 or int(counts[0]) <= 0
            or re.findall(r'(?m)^INSTRUMENTATION_CODE: (-?\d+)\s*$', output) != ['-1']
            or any(text in output for text in ('INSTRUMENTATION_FAILED', 'FAILURES!!!',
                                               'INSTRUMENTATION_RESULT: shortMsg='))):
        raise ValueError('Instrumentation completion missing')
    fields, records = {}, []
    for line in output.splitlines():
        match = re.fullmatch(r'INSTRUMENTATION_STATUS: (class|test|current|numtests)=(.*)', line)
        if match:
            if match[1] in fields:
                raise ValueError('Duplicate instrumentation status field')
            fields[match[1]] = match[2]
        code = re.fullmatch(r'INSTRUMENTATION_STATUS_CODE: (-?\d+)', line)
        if code:
            records.append((int(code[1]), fields))
            fields = {}
    count = int(counts[0])
    if fields or [code for code, _ in records] != [1, 0] * count:
        raise ValueError('Instrumentation failed/skipped/unfinished case')
    result = {}
    for i in range(count):
        started, completed = records[i * 2][1], records[i * 2 + 1][1]
        if (started != completed or set(started) != {'class', 'test', 'current', 'numtests'}
                or started['current'] != str(i + 1) or started['numtests'] != str(count)):
            raise ValueError('Instrumentation phase identities/counts differ')
        add(result, resolve(started['class'] + '::' + started['test'], required), 'passed')
    return result


def native_log(path, required):
    result = {}
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        if line.startswith('V5_NATIVE_RESULT '):
            record = json.loads(line.removeprefix('V5_NATIVE_RESULT '))
            if record.get('complete') is not True or record.get('media_protocol') != PROTOCOL:
                raise ValueError('Native script did not finish')
            for node in record['returned_nodes']:
                add(result, resolve(node, required), 'passed')
    if not result:
        raise ValueError('No completed native observations')
    return result


def merge(groups, required):
    result = {}
    for group in groups:
        for node, status in group.items():
            add(result, node, status)
    if set(result) != required:
        raise ValueError(f'Exact case set differs: missing={sorted(required - result.keys())}; '
                         f'unexpected={sorted(result.keys() - required)}')
    return result


def functional_web_nodes(required):
    return {node for node in required
            if node.startswith(('web/tests/browser/', 'web/tests/restart/'))}


def local_capture_tail(path):
    """Recheck the local native capture/consumption chain and independent PCM."""
    here = Path(__file__).resolve().parent / 'observations'
    value = read_json(path)
    if (value.get('case') != 'NativeCaptureTailTest::inFlightFrameReachesIndependentPeerAndNativePlayback'
            or value.get('scope') != 'emulator_native_tail' or value.get('success') is not True
            or value.get('cleanup_complete') is not True or value.get('primary_failure') is not None
            or value.get('cleanup_failure') is not None):
        raise ValueError('Local native capture or cleanup failed')
    trace = runpy.run_path(str(here / 'assess-runtime-traces.py'))
    raw = runpy.run_path(str(here / 'runner/assess-android-tail.py'))
    capture = trace['capture_tail'](value['trace'], value['burst_id'])
    pcm = {}
    for name in ('source', 'rendered'):
        data = base64.b64decode(value[name + '_pcm_base64'], validate=True)
        if hashlib.sha256(data).hexdigest() != value[name + '_pcm_sha256']:
            raise ValueError('Local native PCM digest differs: ' + name)
        pcm[name] = data
    signal = raw['assess'](pcm['source'], pcm['rendered'])
    return {'capture': capture, 'signal': signal}
