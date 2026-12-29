"""Run the repeatable Windows development checks against named, reviewed tests."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import time
from uuid import uuid4
from xml.etree import ElementTree
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
DISCOVERY = ROOT / 'tests/protocol_v5/discovery.json'
EVIDENCE = runpy.run_path(str(ROOT / 'tests/local/check-v5-evidence.py'))
PUBLIC = runpy.run_path(str(ROOT / 'scripts/build-inputs.py'))
REUSE = runpy.run_path(str(ROOT / 'scripts/local-test-evidence.py'))
LIFECYCLE = runpy.run_path(str(ROOT / 'scripts/test-run.py'))
COMPONENTS = ('Server', 'Headless', 'Android', 'Web', 'Infrastructure', 'Deployment')

INFRA = """test-protocol-v5-evidence test-build-inputs test-android-diagnostics-snapshot
test-android-detailed-trace test-deployment-probes test-delivery-pipeline test-publication
test-close-acceptance""".split()


def write_json(path, value):
    LIFECYCLE['write'](path, value)


def snapshot():
    files = PUBLIC['source_files'](ROOT)
    ref = subprocess.run(['git', 'rev-parse', '--verify', '--quiet', 'HEAD'],
                         cwd=ROOT, text=True, capture_output=True)
    if ref.returncode not in (0, 1):
        ref.check_returncode()
    head = ref.stdout.strip() if ref.returncode == 0 else None
    return {'head': head, 'source_sha256': hashlib.sha256(PUBLIC['canonical'](files)).hexdigest(),
            'files': files}


def required_nodes(nodes, owners):
    required = set()
    for owner in owners:
        group = {n for n in nodes if n.split('::', 1)[0] == owner}
        if not group:
            raise ValueError('No registered cases for ' + owner)
        required.update(group)
    return required


def junit_results(paths, expected, kind, started):
    groups = []
    for path in paths:
        if path.stat().st_mtime < int(started):
            raise ValueError(f'Stale XML file: {path}')
        if kind == 'gradle':
            stamp = ElementTree.parse(path).getroot().attrib['timestamp']
            if stamp.endswith('Z'):
                stamp = stamp[:-1] + '+00:00'
            when = datetime.fromisoformat(stamp)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if when.timestamp() < int(started):
                raise ValueError(f'Stale Gradle execution: {path}')
        groups.append(EVIDENCE['junit'](path, expected, kind))
    if not expected or not groups:
        raise ValueError('Empty local test selection or reports')
    return EVIDENCE['merge'](groups, expected)


class LocalRun:
    def __init__(self, directory, pwsh, nodes):
        self.directory = directory
        self.pwsh = pwsh
        self.nodes = nodes
        self.commands = []
        self.cases = {}
        self.retain_evidence = False
        self.web_dist = None
        self.frozen_web = None
        self.cleanup_errors = []

    def command(self, name, args, *, cwd=ROOT, env=None, timeout=180):
        args = list(map(str, args))
        log = self.directory / (name + '.log')
        entry = dict(name=name, argv=args, cwd=str(cwd), log=log.name, environment=env or {})
        self.commands.append(entry)
        print('Running', name, flush=True)
        with log.open('xb') as stream:
            try:
                result = subprocess.run(
                    [sys.executable, ROOT / 'scripts/run-bounded.py', str(timeout), *args],
                    cwd=cwd, env=os.environ | {'PYTHONDONTWRITEBYTECODE': '1'} | (env or {}),
                    stdout=stream, stderr=subprocess.STDOUT)
            except BaseException as error:
                entry['error'] = str(error)
                raise
        entry['exit_code'] = result.returncode
        if result.returncode:
            raise RuntimeError(f'{name} exited {result.returncode}. See {log}')
        return log

    def powershell(self, name, script, *args, timeout=180):
        return self.command(name, [self.pwsh, '-NoProfile', '-File', ROOT / script, *args], timeout=timeout)

    def pytest(self, name, files, env=None, extra=()):
        expected = required_nodes(self.nodes, files)
        linux = expected.intersection(REUSE['MANAGED_EXCLUSIONS'])
        expected -= linux
        extra = [*extra, *('--deselect=' + node for node in sorted(linux))]
        report = self.directory / (name + '.xml')
        started = time.time()
        self.command(name, [sys.executable, '-B', '-m', 'pytest', '--rootdir', ROOT, *files,
                            '-q', '-rA', '-p', 'no:cacheprovider', '--basetemp', self.directory / (name + '-temp'),
                            '--junitxml', report, *extra], env=env)
        self.cases.update(junit_results([report], expected, 'pytest', started))
        self.commands[-1]['reports'] = {report.name: REUSE['sha'](report)}
        self.remove_work(name + '-temp')

    def remove_work(self, name):
        work = self.directory / name
        try:
            if not work.exists():
                return
            if work.resolve() != work or work.parent != self.directory or os.path.ismount(work):
                raise ValueError(f'Unexpected test working directory: {work}')
            shutil.rmtree(work)
        except (ValueError, OSError) as exc:
            self.cleanup_errors.append(f'{work}: {exc}')

    def linux_pytest(self, component, nodes, pythonpath, sources, options=()):
        name = 'linux-' + component
        iid = self.directory / (name + '.iid')
        job = 'zenptt-' + name + '-' + uuid4().hex
        image = job + ':latest'
        ownership = self.directory / name / 'docker-ownership.json'
        ownership.parent.mkdir()
        LIFECYCLE['prepare_named'](ownership, ROOT, job, [image])
        builder = LIFECYCLE['select_builder'](ownership)
        self.command(name + '-build', ['docker', 'buildx', 'build', '--builder', builder, '--load', '--pull=false', '--iidfile', iid,
                                     '--tag', image, '--label', 'org.zenptt.test.run=' + job,
                                     '-f', 'scripts/test-linux-pytest.Dockerfile', component], timeout=600)
        mounts = [arg for source in sources for arg in ('-v', f'{ROOT / source}:/work/{source}:ro')]
        started = time.time()
        report = self.directory / (name + '.xml')
        self.command(name, ['docker', 'run', '--rm', '--name', job, '--label', 'org.zenptt.test.run=' + job,
                            '--network=none', *mounts, '-e', 'PYTHONPATH=' + pythonpath,
                            '-v', f'{self.directory}:/reports:rw', iid.read_text().strip(), 'python', '-m', 'pytest',
                            '--rootdir=.', '-p', 'no:cacheprovider', '-o', 'junit_family=xunit1',
                            '--junitxml=/reports/' + report.name, *options, *nodes])
        self.cases.update(junit_results([report], set(nodes), 'pytest', started))
        self.commands[-1]['reports'] = {report.name: REUSE['sha'](report)}

    def server(self):
        self.pytest('server', REUSE['OWNERS']['server'],
                    {'COVERAGE_FILE': str(self.directory / '.coverage')},
                    ['--cov=server/app', '--cov-report=json:' + str(self.directory / 'server-coverage.json')])
        self.commands[-1]['reports']['server-coverage.json'] = REUSE['sha'](self.directory / 'server-coverage.json')
        self.linux_pytest('server', [REUSE['LINUX_SERVER']], '/work/server', ['server'],
                          ['--cov=server/app', '--cov-report=json:/reports/linux-server-coverage.json'])
        self.commands[-1]['reports']['linux-server-coverage.json'] = REUSE['sha'](self.directory / 'linux-server-coverage.json')
        REUSE['local_server_coverage'](ROOT, self.directory)
        self.command('server-ruff', [sys.executable, '-m', 'ruff', 'check', '--no-cache', 'server/app', 'server/tests'])

    def headless(self):
        files = REUSE['OWNERS']['headless']
        self.pytest('headless', files, {'PYTHONPATH': str(ROOT / 'headless/src')})
        self.linux_pytest('headless', REUSE['LINUX_HEADLESS'], '/work/headless/src',
                          ['headless', 'scripts/test-headless-signal.py', 'examples/qrz_bot', 'tests/protocol_v5'])
        for group in REUSE['CODECS']['GROUPS']:
            self.command('linux-' + group, [sys.executable, 'scripts/test-linux-codecs.py', 'local',
                                           group, '--directory', self.directory], timeout=900)
            cases = REUSE['codec_results'](ROOT, self.directory, group, EVIDENCE, replay=True)
            self.cases.update(cases)
            original = 'linux-ffmpeg.xml' if group == 'ffmpeg' else 'linux-opus.log'
            reports = [original, group + '-identity.json']
            if group == 'opus':
                reports.extend(('linux-process.log', 'linux-process/shutdown.jsonl'))
            self.commands[-1]['reports'] = {n: REUSE['sha'](self.directory / n) for n in reports}
        sessions = self.directory / 'client-sessions'
        self.command('headless-live-sessions', [sys.executable, 'tests/local/sessions/local_sessions.py',
                                                '--directory', sessions], timeout=1200)
        self.commands[-1]['reports'] = {'client-sessions/' + name: REUSE['sha'](sessions / name)
                                        for name in ('result.json', 'functional-boundaries.zip')}
        self.command('headless-ruff', [sys.executable, '-m', 'ruff', 'check', '--no-cache', 'headless/src',
                                       'headless/tests', 'examples/qrz_bot'])
        self.powershell('metadata', 'scripts/test-headless-live.ps1', '-CheckMetadataOnly')
        self.powershell('bot-functional', 'scripts/test-headless-live.ps1', '-FunctionalOnly',
                        '-EvidenceDirectory', self.directory / 'bot-functional', timeout=1500)

    def android(self):
        reports = self.directory / 'jvm'
        runtime = self.directory / 'jvm-runtime.json'
        # Windows must release lint's JARs before the runner retires its build directory.
        args = [ROOT / 'android/gradlew.bat', '--no-daemon', '--console=plain', '-I', ROOT / 'scripts/test-local-jvm.gradle',
                f'-Dzenptt.junit={reports}', f'-Dzenptt.jvmRuntime={runtime}',
                f'-Dzenptt.buildRoot={self.directory / "android-build"}']
        env = {}
        portable_jdk = ROOT / '.cache/jvm-test-jdk17'
        if (portable_jdk / 'release').is_file():
            env['JAVA_HOME'] = str(portable_jdk)
        expected = set()
        for module, classes in REUSE['ANDROID'].items():
            args.extend([f':{module}:testDebugUnitTest', '--rerun'])
            package = 'app.zenptt.' if module == 'app' else 'app.zenptt.headset.'
            expected.update(required_nodes(self.nodes, [package + cls for cls in classes]))
        args.extend(['zenpttJvmRuntime', ':headset:lintDebug', ':app:lintDebug'])
        if not os.environ.get('ANDROID_HOME') and os.environ.get('LOCALAPPDATA'):
            sdk = Path(os.environ['LOCALAPPDATA']) / 'Android/Sdk'
            if sdk.is_dir():
                env['ANDROID_HOME'] = str(sdk)
        started = time.time()
        self.command('android', args, cwd=ROOT / 'android', env=env, timeout=900)
        self.cases.update(junit_results(reports.glob('*/TEST-*.xml'), expected, 'gradle', started))
        self.commands[-1]['reports'] = {p.relative_to(self.directory).as_posix(): REUSE['sha'](p)
                                       for p in reports.glob('*/TEST-*.xml')}
        self.commands[-1]['runtime_sha256'] = REUSE['sha'](runtime)
        self.remove_work('android-build')
        if os.environ.get('ZENPTT_LOCAL_ANDROID'):
            settings = json.loads(Path(os.environ['ZENPTT_LOCAL_ANDROID']).read_bytes())
            directory = self.directory / 'android-client-sessions'
            command = [sys.executable, 'tests/local/sessions/local_sessions.py',
                       '--android', '--directory', directory]
            for key in ('adb', 'serial', 'android-registration', 'android-sdk', 'grpc-python', 'apk-provenance'):
                command.extend(['--' + key, settings[key]])
            self.command('android-live-sessions', command, timeout=1200)
            local_job = json.loads((directory / 'local-job.json').read_bytes())
            functional = set(local_job['local_instrumentation'])
            permission = {node for node in functional if node.startswith('app.zenptt.MicrophonePermissionFlowTest::')}
            log = directory / 'android-functional.log'
            permission_log = directory / 'android-permission.log'
            self.cases.update(EVIDENCE['merge']([EVIDENCE['instrumentation'](log, functional - permission),
                                                EVIDENCE['instrumentation'](permission_log, permission)], functional))
            tail = directory / 'android-codec-current/TAIL.json'
            EVIDENCE['local_capture_tail'](tail)
            self.commands[-1]['reports'] = {p.relative_to(self.directory).as_posix(): REUSE['sha'](p)
                                           for p in (directory / 'result.json', log, permission_log, tail)}

    def web(self, *, source_hash, require_sessions=False):
        windows_override = os.environ.get('ZENPTT_LOCAL_WINDOWS_CHROME')
        chrome = Path(windows_override or
                      (Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Google/Chrome/Application/chrome.exe'))
        linux_image = os.environ.get('ZENPTT_LOCAL_CHROME_IMAGE')
        linux_seccomp = os.environ.get('ZENPTT_LOCAL_CHROME_SECCOMP')
        if linux_image or linux_seccomp:
            if not (linux_image and linux_seccomp):
                raise ValueError('Linux Chrome requires both ZENPTT_LOCAL_CHROME_IMAGE and ZENPTT_LOCAL_CHROME_SECCOMP')
            sessions = ('web-live-receive', 'web-client-sessions', ['--web'])
        elif sys.platform == 'win32' and chrome.is_file():
            sessions = ('web-windows-live-receive', 'web-windows-client-sessions', ['--windows-chrome', chrome])
        elif require_sessions or windows_override:
            raise ValueError('Web functional sessions require an installed Windows Chrome or configured Linux Chrome')
        else:
            sessions = None

        export = self.directory / 'web-export'
        isolate_build = not self.retain_evidence or self.frozen_web is not None
        extra = ('-IsolatedExport',) if isolate_build else ()
        self.powershell('web', 'tests/local/check-v5-local.ps1', '-RunDirectory', self.directory, *extra, timeout=900)
        if isolate_build and self.frozen_web is None:
            self.web_dist = export / 'dist'
        expected = {n for n in self.nodes if n.startswith('web/') and n.split('::')[0].endswith('.test.ts')}
        reports = self.directory / 'v5-web-cases'
        self.cases.update(EVIDENCE['merge']([EVIDENCE['vitest'](reports / file, expected)
                                            for file in ('v5-unit.json', 'v5-codec.json')], expected))
        self.commands[-1]['reports'] = {p.relative_to(self.directory).as_posix(): REUSE['sha'](p)
                                       for p in (reports / 'v5-unit.json', reports / 'v5-codec.json')}

        functional_report = self.directory / 'web-functional.json'
        extra = ('-WebDist', self.web_dist) if self.web_dist else ()
        self.powershell('web-functional', 'scripts/test-web.ps1', '-UseExistingWebBuild', *extra,
                        '-EvidenceDirectory', self.directory / 'web-gate',
                        '-FunctionalOnly', '-FunctionalReport', functional_report, timeout=900)
        functional = EVIDENCE['functional_web_nodes'](self.nodes)
        playwright_reports = (functional_report, self.directory / 'web-restart.json')
        self.cases.update(EVIDENCE['merge']([EVIDENCE['playwright'](path, functional)
                                            for path in playwright_reports], functional))
        self.commands[-1]['reports'] = {p.name: REUSE['sha'](p) for p in playwright_reports}

        pcm = self.directory / 'web-pcm-continuity'
        self.command('web-pcm-control', ['node', 'tests/local/test-browser-clock.mjs'])
        self.command('web-pcm-continuity', ['node', 'tests/local/check-browser-clock.mjs', ROOT, pcm])
        pcm_report = pcm / 'browser-clock-summary.json'
        self.commands[-1]['reports'] = {pcm_report.relative_to(self.directory).as_posix(): REUSE['sha'](pcm_report)}

        if sessions:
            name, folder, options = sessions
            report = self.directory / folder / 'result.json'
            driver = ROOT / 'tests/local/sessions/local_sessions.py'
            env = {'ZENPTT_LOCAL_WEB_DIST': str(self.web_dist or ROOT / 'web/dist'),
                   'ZENPTT_LOCAL_WEB_BUILD_IMAGE': (export / 'image-tag.txt').read_text().strip()} if isolate_build else {}
            self.command(name, [sys.executable, driver, *options, '--directory', report.parent], env=env, timeout=1200)
            build = self.directory / 'web-build'
            PUBLIC['verify_local'](ROOT, build, 'web-build', source_hash)
            prefix = self.web_dist.relative_to(ROOT).as_posix() + '/' if self.web_dist else 'web/dist/'
            artifacts = {'web/dist/' + n[len(prefix):]: h
                         for n, h in EVIDENCE['read_json'](build / 'result.json')['artifacts'].items()
                         if n.startswith(prefix)}
            if self.frozen_web is not None:
                artifacts = self.frozen_web
            expected_build = 'web:' + hashlib.sha256(PUBLIC['canonical'](artifacts)).hexdigest()
            local_cases = set(runpy.run_path(str(driver))['LOCAL_CASES'])
            result = EVIDENCE['read_json'](report)
            if (result.get('schema') != 2 or result.get('implementation') != 'web'
                    or result.get('cleaned') is not True or result.get('source_sha256') != source_hash
                    or not artifacts or result.get('web_artifacts') != artifacts or result.get('build') != expected_build
                    or set(result.get('cases', {})) != local_cases
                    or any(case.get('case_status') != 'pass' for case in result['cases'].values())):
                raise ValueError('Web functional sessions require a complete passing report for the current build')
            self.commands[-1]['reports'] = {report.relative_to(self.directory).as_posix(): REUSE['sha'](report)}

    def infrastructure(self):
        self.pytest('infrastructure', ['tests/protocol_v5/test_corpus.py', 'tests/infrastructure/test-local.py',
                                       'tests/local/sessions/test_android_service_link.py',
                                       'tests/local/sessions/test_android_timing.py',
                                       'tests/local/test_android_acoustic_delay.py'])
        # unittest reports one named result per registered method; a failing subTest
        # also fails the process. pytest's XML counter includes successful subtests
        # for which it does not emit separate testcase elements.
        for script in INFRA:
            path = f'tests/infrastructure/{script}.py'
            expected = required_nodes(self.nodes, [path])
            log = self.command(script, [sys.executable, path, '-v'], timeout=360)
            output = log.read_text(encoding='utf-8-sig')
            seen = {}
            for method, cls in re.findall(r'^(\w+) \(__main__\.(\w+)(?:\.\w+)?\) \.\.\. ok$', output, re.M):
                EVIDENCE['add'](seen, f'{path}::{cls}::{method}', 'passed')
            if not re.search(rf'^Ran {len(seen)} tests? in ', output, re.M):
                raise ValueError(f'{script} has an incomplete case log')
            self.cases.update(EVIDENCE['merge']([seen], expected))
        for script, prefix in [('test-web-gate', 'Web'), ('test-android-instrumentation-gate', 'Instrumentation')]:
            path = f'tests/infrastructure/{script}.ps1'
            extra = ('-FailureEvidencePath', self.directory / 'web-gate-failure.zip') if script == 'test-web-gate' else ()
            log = self.powershell(script, path, *extra, timeout=600)
            marker = prefix + ' gate regression passed: '
            seen = {}
            for line in log.read_text(encoding='utf-8-sig').splitlines():
                if line.startswith(marker):
                    EVIDENCE['add'](seen, path + '::' + line[len(marker):], 'passed')
            expected = required_nodes(self.nodes, [path])
            self.cases.update(EVIDENCE['merge']([seen], expected))

    def deployment(self):
        sdk = Path(os.environ['LOCALAPPDATA']) / 'Android/Sdk'
        env = {'ZENPTT_HTTP_PORT': '127.0.0.1:18082', 'ZENPTT_HTTPS_PORT': '127.0.0.1:18443'}
        if self.web_dist:
            env['ZENPTT_TEST_WEB_DIST'] = str(self.web_dist)
        if not os.environ.get('ANDROID_HOME') and sdk.is_dir():
            env['ANDROID_HOME'] = str(sdk)
        pressure = self.directory / 'caddy-pressure'
        pressure.mkdir()
        log = self.command('caddy-functional', [self.pwsh, '-NoProfile', '-File',
                           ROOT / 'scripts/test-caddy-stack.ps1',
                           '-ProjectName', 'zenptt-local-caddy-' + uuid4().hex,
                           '-EvidenceDirectory', self.directory / 'caddy-stack',
                           '-PressureEvidenceDirectory', pressure], env=env, timeout=900)
        originals = [pressure / 'capture' / name for name in ('pressure.json', 'wire.jsonl')]
        self.commands[-1]['reports'] = {path.relative_to(self.directory).as_posix(): REUSE['sha'](path)
                                       for path in (log, *originals)}
        self.command('installer-lifecycle', [self.pwsh, '-NoProfile', '-File', ROOT / 'scripts/test-linux-installer.ps1',
                     '-EvidenceDirectory', self.directory / 'installer'], env=env, timeout=1500)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('selection', type=str.capitalize, choices=[*COMPONENTS, 'All'])
    parser.add_argument('--pwsh', required=True)
    parser.add_argument('--run-directory', type=Path)
    parser.add_argument('--candidate-record', type=Path, help='Exercise the frozen Web bytes while compiling unit tests in isolation')
    parser.add_argument('--retain-evidence', action='store_true',
                        help='Hand complete successful evidence to the parent acceptance runner')
    args = parser.parse_args()
    components = COMPONENTS if args.selection == 'All' else [args.selection]
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    run_id = f'{stamp}-{uuid4().hex[:12]}'
    directory = args.run_directory or ROOT / 'acceptance/artifacts/local-tests' / run_id
    directory = directory.resolve()
    if not directory.is_relative_to((ROOT / 'acceptance/artifacts').resolve()):
        raise ValueError('Local reports must stay under acceptance/artifacts')
    directory.mkdir(parents=True, exist_ok=False)
    print('Local reports:', directory, flush=True)
    run = LocalRun(directory, args.pwsh, set())
    run.retain_evidence = args.retain_evidence
    summary = {'run_id': run_id, 'started_at': LIFECYCLE['now'](), 'selection': components,
               'status': 'failed', 'components': {}, 'commands': run.commands, 'cases': run.cases,
               'cleanup_errors': run.cleanup_errors, 'cleanup_status': 'pending'}
    try:
        if args.candidate_record:
            candidate = runpy.run_path(str(ROOT / 'scripts/delivery-pipeline.py'))['validate_candidate'](
                ROOT, args.candidate_record.resolve(strict=True))
            with ZipFile(ROOT / candidate['directory'] / 'zenptt-server.zip') as archive:
                run.frozen_web = {name: hashlib.sha256(archive.read(name)).hexdigest() for name in archive.namelist()
                                  if name.startswith('web/dist/') and not name.endswith('/')}
        write_json(directory / 'selection.json', {'components': components})
        baseline = snapshot()
        summary.update(head=baseline['head'], source_sha256=baseline['source_sha256'])
        baseline['dependencies'] = {stage: REUSE['versions'](stage)
                                    for stage in REUSE['DEPENDENCIES'] if REUSE['COMPONENTS'][stage] in components}
        write_json(directory / 'inputs.json', baseline)
        inventory = EVIDENCE['read_json'](DISCOVERY)
        run.nodes = set(inventory['nodes'])
        discovery_command = [sys.executable, 'scripts/check-protocol-v5.py']
        if args.selection == 'Android':
            discovery_command.append('--android-only')
        run.command('discovery', discovery_command)
        for component in components:
            prior = set(run.cases)
            try:
                if component == 'Web':
                    run.web(source_hash=baseline['source_sha256'], require_sessions=args.selection == 'All')
                else:
                    getattr(run, component.lower())()
                if component == 'Android' and args.selection == 'All' and not os.environ.get('ZENPTT_LOCAL_ANDROID'):
                    raise ValueError('Full local coverage requires ZENPTT_LOCAL_ANDROID for native functional checks')
                executed = run.cases.keys() - prior
                owners = {node.split('::', 1)[0] for node in executed}
                missing = set(inventory['local_required_owners'].get(component, ())) - owners
                if missing:
                    raise ValueError('Missing local test owners: ' + ', '.join(sorted(missing)))
                summary['components'][component] = {'status': 'passed', 'cases': len(executed)}
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError, ElementTree.ParseError) as exc:
                print(exc, file=sys.stderr)
                summary['components'][component] = {'status': 'failed', 'error': str(exc)}
                summary.setdefault('primary_error', str(exc))
        current = snapshot()
        current['dependencies'] = {stage: REUSE['versions'](stage) for stage in baseline['dependencies']}
        if current != baseline:
            raise ValueError('Working tree inputs changed during execution')
        if all(c['status'] == 'passed' for c in summary['components'].values()):
            summary['status'] = 'passed'
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError, KeyboardInterrupt) as exc:
        summary.setdefault('primary_error', str(exc) or type(exc).__name__)
        print(exc, file=sys.stderr)
    finally:
        for ownership in sorted(directory.rglob('docker-ownership.json')):
            try:
                if ownership.parent.name in ('linux-server', 'linux-headless', 'web-export'):
                    LIFECYCLE['cleanup'](ownership)
                else:
                    result = LIFECYCLE['recover'](ownership)
                    if result['cleanup_status'] != 'complete':
                        summary['cleanup_errors'].extend(result['cleanup_errors'])
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                summary['cleanup_errors'].append(str(exc))
        if summary['status'] == 'passed' and not args.retain_evidence and not summary['cleanup_errors']:
            try:
                LIFECYCLE['prune'](directory)
                summary['commands'] = [
                    {'name': command['name'], 'exit_code': command.get('exit_code', 0)}
                    for command in run.commands]
            except (OSError, ValueError) as exc:
                summary['cleanup_errors'].append(str(exc))
        summary['cleanup_status'] = 'failed' if summary['cleanup_errors'] else 'complete'
        if summary['cleanup_errors']:
            summary['status'] = 'failed'
        summary['finished_at'] = LIFECYCLE['now']()
        write_json(directory / 'result.json', summary)
    print('Local result:', summary['status'], '-', len(run.cases), 'named passes')
    return int(summary['status'] != 'passed')


if __name__ == '__main__':
    raise SystemExit(main())
