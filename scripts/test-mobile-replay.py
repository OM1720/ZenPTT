"""Own the local stack and evidence for the Web mobile replay entry point."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'scripts'
WEB = ROOT / 'web'
LIFECYCLE = runpy.run_path(str(SCRIPTS / 'test-run.py'))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def bounded(directory, name, args, seconds, *, cwd=ROOT, report=None):
    log = directory / (name + '.log')
    if report is not None:
        report['checks'].append({'name': name, 'log': log.name, 'status': 'started'})
    with log.open('xb') as stream:
        child = subprocess.run(
            [sys.executable, SCRIPTS / 'run-bounded.py', str(seconds), *args],
            cwd=cwd, stdout=stream, stderr=subprocess.STDOUT,
        )
    if report is not None:
        report['checks'][-1].update(status='passed' if child.returncode == 0 else 'failed',
                                   exit_code=child.returncode)
    if child.returncode:
        raise RuntimeError(f'{name} exited with code {child.returncode}. See {log}')


def run(args):
    run_id = uuid4().hex
    directory = args.directory
    dist = Path(os.environ.get('ZENPTT_WEB_DIST') or WEB / 'dist').resolve()
    if directory.is_relative_to(dist):
        raise ValueError('Replay output must be outside the Web build')
    directory.mkdir(parents=True, exist_ok=False)
    report = dict(run_id=run_id, started_at=LIFECYCLE['now'](), mode=args.mode,
                  stack='existing' if args.existing_stack else 'owned', status='failed',
                  primary_error=None, collection_errors=[], cleanup_errors=[], checks=[])
    worker = directory / 'observations'
    ownership = directory / 'docker-ownership.json'
    probe_dir = directory / 'audio-probe'
    probe = probe_dir / 'audio-render-probe.js'
    result_path = directory / 'result.json'
    compose = None
    try:
        if args.existing_stack and args.resume_window_ms is not None:
            raise ValueError('Resume window requires an owned replay stack')
        # A borrowed stack serves its own probe. The worker must not write there.
        os.environ.pop('ZENPTT_WEB_AUDIO_DIRECTORY', None)
        assets = [dist / 'index.html', *sorted((dist / 'assets').iterdir())]
        hashes = {path.relative_to(dist).as_posix(): digest(path) for path in assets}
        report['assets'] = hashes
        report['build_id'] = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
        report['trace_sha256'] = digest(args.trace)
        report['phrase_sha256'] = digest(args.phrase)
        if not args.existing_stack:
            docker = shutil.which('docker')
            if not docker:
                raise FileNotFoundError('Docker executable is unavailable')
            project = report['project'] = 'zenptt-mobile-replay-' + run_id
            staged_dist = directory / 'www'
            shutil.copytree(dist, staged_dist, ignore=shutil.ignore_patterns('test-audio'))
            (staged_dist / 'test-audio').mkdir()
            probe_dir.mkdir()
            os.environ.update(ZENPTT_TEST_WEB_DIST=str(staged_dist), ZENPTT_WEB_DIST=str(staged_dist),
                              ZENPTT_WEB_AUDIO_DIRECTORY=str(probe_dir),
                              ZENPTT_WEB_TEST_PORT='127.0.0.1:')
            compose = ['compose', '-p', project, '--env-file', 'server.local.env',
                       '-f', 'compose.yaml', '-f', 'web/compose.test.yaml']
            if args.resume_window_ms is not None:
                override = directory / 'compose-replay.json'
                LIFECYCLE['write'](override, {'services': {'zenptt-server': {
                    'environment': {'RESUME_WINDOW_MS': str(args.resume_window_ms)}}}})
                compose += ['-f', str(override)]
            LIFECYCLE['prepare'](ownership, ROOT, project, compose)
            bounded(directory, 'stack-start', [docker, *compose, 'up', '--build', '-d', '--wait',
                    '--wait-timeout', '70', 'zenptt-server', 'caddy'], 240, report=report)
            listening = LIFECYCLE['docker'](*compose, 'port', 'caddy', '80', cwd=ROOT).stdout.strip()
            if not re.fullmatch(r'127\.0\.0\.1:[1-9][0-9]{0,4}', listening):
                raise RuntimeError(f'Expected an isolated loopback port, received {listening!r}')
            os.environ['ZENPTT_WEB_URL'] = f'http://{listening}/web/'
        replay = [args.node, '--experimental-strip-types', WEB / 'tests/mobileReplay.mjs',
                  '--worker', args.trace, args.phrase, worker, args.mode]
        if args.existing_stack:
            replay.append('--mounted-probe')
        bounded(directory, 'replay', replay, 480, cwd=WEB, report=report)
        observed = json.loads((worker / 'result.json').read_bytes())
        if (observed['assets'] != hashes or observed['trace_sha256'] != report['trace_sha256']
                or observed['phrase_sha256'] != report['phrase_sha256']):
            raise ValueError('Replay inputs differ from the frozen build, trace or phrase')
        if not args.existing_stack and not probe.is_file():
            raise ValueError('The replay did not use its mounted audio probe')
        report.update(observed, status='passed')
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        report['primary_error'] = str(error) or type(error).__name__
        print(report['primary_error'], file=sys.stderr)
        # An unqualified run can still provide the completed calibration summary.
        original = worker / 'result.json'
        if original.is_file():
            try:
                report['observation'] = json.loads(original.read_bytes())
            except (OSError, ValueError) as error:
                report['collection_errors'].append(str(error))
    finally:
        report['audio_probe_created'] = probe.is_file()
        if ownership.exists():
            try:
                bounded(directory, 'stack-logs', [docker, *compose, 'logs', '--no-color', '--timestamps'], 45)
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                report['collection_errors'].append(str(error))
            try:
                LIFECYCLE['cleanup'](ownership)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                report['cleanup_errors'].append(str(error))
        try:
            probe.unlink(missing_ok=True)
            if probe_dir.exists():
                probe_dir.rmdir()
        except OSError as error:
            report['cleanup_errors'].append(str(error))
        if report['status'] == 'passed' and not (report['cleanup_errors'] or report['collection_errors']):
            try:
                LIFECYCLE['prune'](directory)
                for check in report['checks']:
                    del check['log']
            except (OSError, ValueError) as error:
                report['cleanup_errors'].append(str(error))
        if report['cleanup_errors'] or report['collection_errors']:
            report['status'] = 'failed'
        report['cleanup_status'] = 'failed' if report['cleanup_errors'] else 'complete'
        report['finished_at'] = LIFECYCLE['now']()
        LIFECYCLE['write'](result_path, report)
        print(f"Mobile replay {report['status']}. Result: {result_path}")
    return int(report['status'] != 'passed')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--node', default='node')
    parser.add_argument('trace', type=Path)
    parser.add_argument('phrase', type=Path)
    parser.add_argument('directory', type=Path)
    parser.add_argument('mode', choices=('qualify', 'measure', 'variation'), nargs='?', default='measure')
    parser.add_argument('--existing-stack', action='store_true')
    parser.add_argument('--resume-window-ms', type=int)
    args = parser.parse_args()
    for key in ('trace', 'phrase', 'directory'):
        setattr(args, key, getattr(args, key).resolve())
    try:
        sys.exit(run(args))
    except (OSError, ValueError) as error:
        sys.exit(str(error))
