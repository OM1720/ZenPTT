"""Record version acceptance and retire the reviewed local test runs."""

import argparse
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
RECORDS = runpy.run_path(str(Path(__file__).with_name('build-inputs.py')))
SUMMARY_FIELDS = ('status', 'selection', 'components', 'head', 'source_sha256', 'input_sha256',
                  'method_sha256', 'environment_sha256', 'finished_at', 'summary')
RUN_ID = re.compile(r'[0-9]{14}-[a-f0-9]{12}')
DIRECT_RUN = re.compile(r'direct-tests/(?:(?P<attempt>[0-9]{14}-[a-f0-9]{12})-)?(?P<id>[a-f0-9]{32})')


def is_sha256(value):
    return isinstance(value, str) and re.fullmatch(r'[a-fA-F0-9]{64}', value)


def is_commit_id(value):
    return isinstance(value, str) and re.fullmatch(r'(?:[a-f0-9]{40}|[a-f0-9]{64})', value)


def load_plan(raw):
    plan = RECORDS['parse_record'](raw.decode('utf-8-sig'))
    if (not isinstance(plan, dict) or set(plan) - {'version', 'build_sha256', 'summary', 'runs', 'delivery'}
            or not {'version', 'build_sha256', 'summary', 'runs'} <= plan.keys()
            or not isinstance(plan['version'], str)
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.+_-]{0,63}', plan['version'])
            or not is_sha256(plan['build_sha256']) or not isinstance(plan['summary'], str)
            or not plan['summary'].strip() or not isinstance(plan['runs'], list)):
        raise ValueError('Expected a version, build SHA-256, acceptance summary and run list')
    plan['build_sha256'] = plan['build_sha256'].lower()
    selected = []
    for run in plan['runs']:
        if (not isinstance(run, dict) or set(run) - {'directory', 'disposition', 'result_sha256', 'reason', 'keep_files', 'docker_owners'}
                or not isinstance(run.get('directory'), str)
                or run.get('disposition') not in ('retire', 'retain')
                or ('result_sha256' in run and not is_sha256(run['result_sha256']))
                or not isinstance(run.get('reason', ''), str)):
            raise ValueError('Invalid acceptance run entry')
        parts = run['directory'].split('/')
        if (any(not p or p in ('.', '..') or p.endswith((' ', '.')) or re.search(r'[\\:*?"<>|\x00-\x1f]', p)
                for p in parts) or parts[0].casefold() in ('accepted-versions', 'disposable')):
            raise ValueError(f'Invalid artifact-relative run directory: {run["directory"]}')
        folded = tuple(p.casefold() for p in parts)
        if any(folded[:len(other)] == other or other[:len(folded)] == folded for other in selected):
            raise ValueError(f'Overlapping run directories: {run["directory"]}')
        selected.append(folded)
        direct = DIRECT_RUN.fullmatch('/'.join(folded[:2]))
        if (folded == ('direct-tests',) or direct and
                (len(parts) != 2 or run['directory'] != run['directory'].casefold()
                 or (direct['attempt'] and 'delivery' not in plan))):
            raise ValueError(f'Expected an exact direct-test run owned by this closure: {run["directory"]}')
        if 'docker_owners' in run and ('delivery' not in plan or not isinstance(run['docker_owners'], dict)
                                      or not all(is_sha256(v) for v in run['docker_owners'].values())):
            raise ValueError('Invalid Docker ownership receipts')
        if 'keep_files' in run:
            keep = run['keep_files']
            if (run['disposition'] != 'retire' or not isinstance(keep, dict)
                    or not run.get('reason', '').strip() or not keep):
                raise ValueError('Selected evidence requires a reviewed retirement and reason')
            for name, digest in keep.items():
                if (any(not p or p in ('.', '..') or p.endswith((' ', '.')) or
                        re.search(r'[\\:*?"<>|\x00-\x1f]', p) or Path(p).is_reserved()
                        for p in name.split('/')) or not is_sha256(digest)):
                    raise ValueError('Invalid selected evidence path or digest')
            if len({n.casefold() for n in keep}) != len(keep):
                raise ValueError('Duplicate selected evidence path')
        if run['disposition'] == 'retire' and 'result_sha256' not in run:
            raise ValueError(f'Retirement requires a result SHA-256: {run["directory"]}')
        if run['disposition'] == 'retain' and not run.get('reason', '').strip():
            raise ValueError(f'Retention requires a reason: {run["directory"]}')
        if 'result_sha256' in run:
            run['result_sha256'] = run['result_sha256'].lower()
    if 'delivery' in plan:
        delivery = plan['delivery']
        if (not isinstance(delivery, dict) or set(delivery) - {
                'run_id', 'echo', 'source_commit', 'stand_acceptance_sha256',
                'retire_candidates', 'retire_published_apks', 'retain_stand'}
                or not re.fullmatch(r'[0-9]{14}-[a-f0-9]{12}', str(delivery.get('run_id', '')))
                or not isinstance(delivery.get('echo'), str)
                or not isinstance(delivery.get('retire_candidates', []), list)):
            raise ValueError('Invalid deployed delivery manifest')
        if 'retain_stand' in delivery and not (isinstance(delivery['retain_stand'], str) and delivery['retain_stand'].strip()):
            raise ValueError('Retaining a stand job requires a reason')
        if 'source_commit' in delivery and not is_commit_id(delivery['source_commit']):
            raise ValueError('Expected the full Git SHA for delivery.source_commit')
        if 'stand_acceptance_sha256' in delivery and not is_sha256(delivery['stand_acceptance_sha256']):
            raise ValueError('Expected the SHA-256 of the completed stand acceptance')
        run_dir = 'releases/' + delivery['run_id']
        entries = {entry['directory']: entry for entry in plan['runs']}
        for required in (run_dir, delivery['echo']):
            if required not in entries or 'result_sha256' not in entries[required]:
                raise ValueError('Review the exact deployment and ECHO run directories and result hashes')
        if run_dir == delivery['echo']:
            raise ValueError('Expected separate deployment and ECHO receipts')
        candidates = list(delivery.get('retire_candidates', []))
        if any(not isinstance(n, str) or not re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9._-]*[a-zA-Z0-9_-])?', n) for n in candidates):
            raise ValueError('Invalid candidate directory name')
        apks = delivery.get('retire_published_apks', {})
        if (not isinstance(apks, dict) or any(not re.fullmatch(r'zenptt-[1-9][0-9]*\.apk', n)
                                               or not is_sha256(h) for n, h in apks.items())):
            raise ValueError('Invalid reviewed local APK list')
        entries[run_dir]['deployed'] = True
    return plan


def checked_stat(path, kind):
    info = path.lstat()
    if (not kind(info.st_mode)
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f'Unexpected file type or redirected path: {path}')
    return info


def directory(root, path, *, create=False):
    info = root.stat()
    device = info.st_dev
    current = root
    for part in path.relative_to(root).parts:
        current /= part
        try:
            info = checked_stat(current, stat.S_ISDIR)
        except FileNotFoundError:
            if not create:
                return None
            current.mkdir(exist_ok=True)
            info = checked_stat(current, stat.S_ISDIR)
        if info.st_dev != device or os.path.ismount(current):
            raise ValueError(f'Unexpected mounted directory: {current}')
    if path.resolve(strict=True) != path:
        raise ValueError(f'Unexpected directory alias: {path}')
    return [info.st_dev, info.st_ino]


def ignored(root, path):
    name = path.relative_to(root).as_posix()
    if (subprocess.check_output(['git', '--literal-pathspecs', 'ls-files', '-z', '--', name],
                                cwd=root, timeout=15)
            or subprocess.run(['git', 'check-ignore', '--quiet', '--', name], cwd=root, timeout=15).returncode):
        raise ValueError(f'Expected ignored and untracked evidence: {name}')


def tree_bytes(path, *, direct=False):
    """Inspect every entry before recursive deletion, including Windows junctions."""
    pending = [path]
    device = path.stat().st_dev
    total = 0
    while pending:
        for item in pending.pop().iterdir():
            # pytest's current aliases are leaf symlinks. rmtree unlinks them
            # without walking their targets, including after staging.
            if (direct and item.is_relative_to(path / 'pytest') and item.name.endswith('current')
                    and item.is_symlink()):
                continue
            info = checked_stat(item, lambda mode: stat.S_ISREG(mode) or stat.S_ISDIR(mode))
            if info.st_dev != device:
                raise ValueError(f'Unexpected mounted entry: {item}')
            if stat.S_ISDIR(info.st_mode):
                if os.path.ismount(item):
                    raise ValueError(f'Unexpected mounted directory: {item}')
                pending.append(item)
            else:
                total += info.st_size
    return total


def read_result(run, source):
    report_path = source / 'result.json'
    checked_stat(report_path, stat.S_ISREG)
    raw = report_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != run['result_sha256']:
        raise ValueError(f'Run result SHA-256 differs: {run["directory"]}')
    report = RECORDS['parse_record'](raw.decode('utf-8-sig'))
    if not isinstance(report, dict):
        raise ValueError(f'Expected a run result object: {run["directory"]}')
    direct = DIRECT_RUN.fullmatch(run['directory'])
    direct_pending = (direct and report.get('status') == 'failed' and report.get('finished_at')
                      and report.get('run_id') == Path(run['directory']).name
                      and report.get('cleanup_status') == 'pending')
    if run['disposition'] == 'retire':
        deployed = (report.get('status') == 'deployed' and report.get('stage') == 'public-endpoints'
                    and report.get('dispatch_attempted') is True and run.get('deployed') is True)
        local_pass = report.get('status') == 'local-passed' and report.get('dispatch_attempted') is False
        if ((report.get('status') not in ('passed', 'failed') and not deployed and not local_pass) or report.get('keep_running')
                or report.get('finalized', True) is not True or report.get('execution_complete', True) is not True
                or (report.get('cleanup_status', 'complete') != 'complete' and not direct_pending)
                or report.get('collection_errors') or report.get('cleanup_errors')):
            raise ValueError(f'Run execution, collection or cleanup is incomplete: {run["directory"]}')
        if report['status'] == 'failed' and not run.get('reason', '').strip():
            raise ValueError(f'Retiring a failed run requires a resolution: {run["directory"]}')
    return report


def snapshot_run(root, run, source):
    identity = directory(root, source)
    if identity is None:
        raise ValueError(f'Run directory is missing: {run["directory"]}')
    records = dict(run)
    direct = DIRECT_RUN.fullmatch(run['directory'])
    if direct and direct['attempt'] and 'result_sha256' not in run:
        raise ValueError(f'Registered direct test requires a reviewed result: {source}')
    if 'result_sha256' in run:
        report = read_result(run, source)
        if direct and direct['attempt'] and (not report.get('finished_at')
                                             or report.get('run_id') != source.name):
            raise ValueError(f'Registered direct test is unfinished or has the wrong identity: {source}')
        if direct and report.get('status') == 'failed' and run['disposition'] == 'retire':
            required = {'result.json'}
            if os.path.lexists(source / 'command.log'):
                required.add('command.log')
            if not required <= run.get('keep_files', {}).keys():
                raise ValueError(f'Preserve the original failed direct-test evidence in {source}')
        records['result'] = {key: report[key] for key in SUMMARY_FIELDS if key in report}
        if isinstance(report.get('cases'), (list, dict)):
            records['result']['case_count'] = len(report['cases'])
        if isinstance(report.get('commands'), list):
            records['result']['commands'] = [{k: c[k] for k in ('log', 'exit_code') if k in c}
                                              for c in report['commands'] if isinstance(c, dict)]
        if isinstance(report.get('stages'), list):
            records['result']['stages'] = [{k: s[k] for k in ('name', 'status', 'exit_code') if k in s}
                                            for s in report['stages'] if isinstance(s, dict)]
    if run['disposition'] == 'retire':
        records.update(directory_identity=identity, file_bytes=tree_bytes(source, direct=bool(direct)))
    return records


@contextmanager
def acceptance_lock(path):
    try:
        checked_stat(path, stat.S_ISREG)
    except FileNotFoundError:
        pass
    with path.open('a+b') as lock:
        if os.name == 'nt':
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def save_summary(path, value):
    temporary = None
    try:
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            json.dump(value, output, indent=2, ensure_ascii=False, allow_nan=False)
            output.write('\n')
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    if RECORDS['read_record'](path) != value:
        raise ValueError(f'Saved summary could not be verified: {path}')


def register_attempt(root, release_id, attempt):
    """Reserve ownership under the release lock before the attempt can create resources."""
    if not all(RUN_ID.fullmatch(n) for n in (release_id, attempt)):
        raise ValueError('Invalid release or attempt ID')
    releases = root / 'acceptance/artifacts/releases'
    registry = releases / release_id / 'attempts.json'
    if attempt == release_id:
        members = []
    else:
        directory(root, registry.parent)
        checked_stat(registry, stat.S_ISREG)
        members = RECORDS['read_record'](registry)
        if not isinstance(members, list) or not members or members[0] != release_id or attempt in members:
            raise ValueError('Invalid release attempt registry')
        for receipt in (releases.parent / 'accepted-versions').glob('release-*.json'):
            if RECORDS['read_record'](receipt).get('release_id') == release_id:
                raise ValueError('This release was already closed')
        for prior in members:
            if not isinstance(prior, str) or not RUN_ID.fullmatch(prior):
                raise ValueError('Invalid prior attempt')
            prior_dir = releases / prior
            directory(root, prior_dir)
            checked_stat(prior_dir / 'release-id.json', stat.S_ISREG)
            if RECORDS['read_record'](prior_dir / 'release-id.json') != release_id:
                raise ValueError('Earlier attempt belongs to another release')
            checked_stat(prior_dir / 'result.json', stat.S_ISREG)
            prior_result = RECORDS['read_record'](prior_dir / 'result.json')
            if prior_result.get('status') not in ('failed', 'passed', 'local-passed', 'deployed'):
                raise ValueError('Earlier attempt has no terminal result')
            if prior_result['status'] == 'deployed':
                raise ValueError('Finish acceptance of the deployed attempt before another release')
            if (prior_dir / 'dispatch.log').exists() and not (prior_dir / 'installed.json').is_file():
                raise ValueError('Reconcile the existing stand job before another attempt')
    attempt_dir = releases / attempt
    if os.path.lexists(attempt_dir):
        raise ValueError('Attempt directory is already occupied')
    if attempt == release_id:
        attempt_dir.mkdir()
    save_summary(registry, [*members, attempt])
    if attempt != release_id:
        attempt_dir.mkdir()
    save_summary(attempt_dir / 'release-id.json', release_id)


def release_attempts(root, run_id):
    releases = root / 'acceptance/artifacts/releases'
    marker = releases / run_id / 'release-id.json'
    if not os.path.lexists(marker):
        if RECORDS['read_record'](releases / run_id / 'result.json').get('release_id'):
            raise ValueError('Missing release ownership record')
        return None, [run_id]  # Historical, independently identified run.
    checked_stat(marker, stat.S_ISREG)
    owner = RECORDS['read_record'](marker)
    if not isinstance(owner, str) or not RUN_ID.fullmatch(owner):
        raise ValueError('Invalid release owner')
    registry = releases / owner / 'attempts.json'
    directory(root, registry.parent)
    checked_stat(registry, stat.S_ISREG)
    attempts = RECORDS['read_record'](registry)
    if (not isinstance(attempts, list) or not attempts or attempts[0] != owner or run_id not in attempts
            or any(not isinstance(n, str) or not RUN_ID.fullmatch(n) for n in attempts)
            or len(set(attempts)) != len(attempts)):
        raise ValueError('Invalid release attempt registry')
    for n in attempts:
        folder = releases / n
        directory(root, folder)
        checked_stat(folder / marker.name, stat.S_ISREG)
        if RECORDS['read_record'](folder / marker.name) != owner:
            raise ValueError('Attempt owner changed')
    return owner, attempts


def reserve_direct_run(root, attempt, folder):
    """Reserve the exact output path before a direct test creates files."""
    relative = folder.relative_to(root / 'acceptance/artifacts').as_posix()
    direct = DIRECT_RUN.fullmatch(relative)
    if not direct or direct['attempt'] != attempt:
        raise ValueError('Invalid direct-test attempt ID')
    artifacts = root / 'acceptance/artifacts'
    lock = artifacts / 'releases/release.lock'
    if directory(root, lock.parent) is None:
        raise ValueError('Register the release attempt before starting its direct test')
    with acceptance_lock(lock):
        owner, _ = release_attempts(root, attempt)
        records = artifacts / 'accepted-versions'
        if (not owner or os.path.lexists(records / '.delivery-pending.json')
                or any(RECORDS['read_record'](receipt).get('release_id') == owner
                       for receipt in records.glob('release-*.json'))):
            raise ValueError('Direct tests require an open registered release attempt')
        directory(root, folder.parent, create=True)
        folder.mkdir()


def direct_runs(root, attempts):
    artifacts = root / 'acceptance/artifacts'
    folder = artifacts / 'direct-tests'
    if directory(root, folder) is None:
        return set()
    return {path.relative_to(artifacts).as_posix() for attempt in attempts for path in folder.glob(attempt + '-*')
            if DIRECT_RUN.fullmatch(path.relative_to(artifacts).as_posix())}


def registered_scratch(root, attempts):
    """Read external working paths recorded by an attempt before use."""
    paths = {}
    for attempt in attempts:
        record = root / 'acceptance/artifacts/releases' / attempt / 'external-scratch.json'
        if not os.path.lexists(record):
            continue
        directory(root, record.parent)
        checked_stat(record, stat.S_ISREG)
        entries = RECORDS['read_record'](record)
        if not isinstance(entries, dict):
            raise ValueError(f'Expected a mapping of scratch paths to owners: {record}')
        for name, owner in entries.items():
            parts = name.split('/')
            if (any(not p or p in ('.', '..') or p.endswith((' ', '.')) or Path(p).is_reserved()
                    or re.search(r'[\\:*?"<>|\x00-\x1f]', p) for p in parts)
                    or not isinstance(owner, str) or not owner.strip()):
                raise ValueError(f'Invalid external scratch path or owner: {name}')
            paths[name] = owner
    return paths


def verify_scratch_absent(root, paths):
    for name, owner in paths.items():
        path = root / name
        if directory(root, path.parent) is not None and os.path.lexists(path):
            raise ValueError(f'Registered scratch still exists: {name} (owner: {owner})')


def preserve_selected(root, records, run_id, runs):
    for entry in runs:
        for name, expected in entry.get('keep_files', {}).items():
            dest = records / 'evidence' / run_id / entry['directory'] / name
            directory(root, dest.parent, create=True)
            if not os.path.lexists(dest):
                source = records.parent / entry['directory'] / name
                directory(root, source.parent)
                checked_stat(source, stat.S_ISREG)
                with NamedTemporaryFile(dir=dest.parent, delete=False) as out:
                    tmp = Path(out.name)
                try:
                    shutil.copyfile(source, tmp)
                    if RECORDS['digest'](tmp) != expected:
                        raise ValueError(f'Selected evidence changed: {name}')
                    tmp.replace(dest)
                finally:
                    tmp.unlink(missing_ok=True)
            checked_stat(dest, stat.S_ISREG)
            if RECORDS['digest'](dest) != expected:
                raise ValueError(f'Retained evidence differs: {name}')


def retirement_location(root, source, staged, record):
    live = directory(root, source)
    moving = directory(root, staged)
    if live is not None and moving is not None:
        raise ValueError(f'Run exists in two locations: {record["directory"]}')
    if live is None and moving is None:
        return None
    current = source if live is not None else staged
    if (live if live is not None else moving) != record.get('directory_identity'):
        raise ValueError(f'Run directory identity changed: {current}')
    ignored(root, current)
    size = tree_bytes(current, direct=bool(DIRECT_RUN.fullmatch(record['directory'])))
    original_size = record.get('file_bytes')
    if (type(original_size) is not int or size > original_size
            or (current == source and size != original_size)):
        raise ValueError(f'Run size changed: {current}')
    if 'candidate_files' in record:
        expected = record['candidate_files']
        remaining = candidate_inventory(current)
        if ((current == source and remaining.keys() != expected.keys())
                or any(name not in expected or digest != expected[name] for name, digest in remaining.items())):
            raise ValueError(f'Reviewed candidate contents changed: {current}')
    elif current == source or os.path.lexists(current / 'result.json'):
        read_result(record, current)
    return current


def close_acceptance(root, manifest_path, *, stand_key=None):
    root = root.resolve(strict=True)
    manifest_path = manifest_path.resolve(strict=True)
    raw = manifest_path.read_bytes()
    plan = load_plan(raw)
    manifest_hash = hashlib.sha256(raw).hexdigest()
    key = f'{plan["version"]}-{plan["build_sha256"]}'
    artifacts = root / 'acceptance/artifacts'
    records = artifacts / 'accepted-versions'
    disposable = artifacts / 'disposable/acceptance' / key
    path = records / (key + '.json')
    ignored(root, records)
    directory(root, records, create=True)
    with acceptance_lock(records / '.lock'):
        transaction = records / '.delivery-pending.json'
        if 'delivery' in plan:
            release_lock = artifacts / 'releases/release.lock'
            directory(root, release_lock.parent, create=True)
            with acceptance_lock(release_lock):
                return close_delivery(root, manifest_path, plan, manifest_hash, transaction, stand_key=stand_key)
        if os.path.lexists(transaction):
            raise ValueError('Finish the pending delivery closure first')
        return close_runs(root, manifest_path, plan, manifest_hash, path, disposable)


def verify_run_cleanup(root, artifacts, runs, disposable):
    for run in runs:
        source = artifacts / run['directory']
        if run['disposition'] == 'retire':
            for path in (source, disposable / run['directory']):
                if os.path.lexists(path):
                    raise ValueError(f'Selected run still exists: {path}')
        else:
            if directory(root, source) is None:
                raise ValueError(f'Retained run disappeared: {source}')
            if 'result_sha256' in run:
                read_result(run, source)


def close_runs(root, manifest_path, plan, manifest_hash, path, disposable):
    artifacts = root / 'acceptance/artifacts'
    targets = [(run, artifacts / run['directory'], disposable / run['directory']) for run in plan['runs']]
    for run, source, staged in targets:
        if (run['disposition'] == 'retire'
                and any(manifest_path.is_relative_to(folder) for folder in (source, staged))):
            raise ValueError('Acceptance manifest must stay outside retired run directories')
    resuming = os.path.lexists(path)
    if resuming:
        checked_stat(path, stat.S_ISREG)
        summary = RECORDS['read_record'](path)
        if not isinstance(summary, dict) or summary.get('manifest_sha256') != manifest_hash:
            raise ValueError('Acceptance was already recorded from a different manifest')
        cleanup = summary.get('cleanup')
        if (not isinstance(summary.get('runs'), list) or not isinstance(cleanup, dict)
                or cleanup.get('status') not in ('pending', 'complete')):
            raise ValueError('Invalid cleanup state in saved acceptance summary')
        if cleanup['status'] == 'complete':
            return path, cleanup
    else:
        summary = {**plan, 'manifest_sha256': manifest_hash, 'accepted_at': datetime.now(timezone.utc).isoformat(),
                   'runs': [snapshot_run(root, run, source) for run, source, _ in targets],
                   'cleanup': {'status': 'pending'}}

    pending = []
    for (run, source, staged), record in zip(targets, summary['runs'], strict=True):
        if not isinstance(record, dict) or any(record.get(key) != value for key, value in run.items()):
            raise ValueError('Run identity differs from the recorded acceptance manifest')
        if run['disposition'] == 'retire':
            current = retirement_location(root, source, staged, record)
            if current is None and not resuming:
                raise ValueError(f'Run disappeared before closing acceptance: {source}')
            pending.append((record, source, staged, current))
    if 'delivery' not in plan:
        preserve_selected(root, path.parent, path.stem, plan['runs'])
    save_summary(path, summary)
    before = shutil.disk_usage(artifacts).free
    for record, source, staged, current in pending:
        if current is None:
            continue
        if current == source:
            directory(root, staged.parent, create=True)
            if retirement_location(root, source, staged, record) != source:
                raise ValueError(f'Run changed before staging: {source}')
            source.rename(staged)
        if retirement_location(root, source, staged, record) != staged:
            raise ValueError(f'Run changed before deletion: {staged}')
        shutil.rmtree(staged)
        for parent in staged.parents:
            if parent == disposable.parent:
                break
            try:
                parent.rmdir()
            except OSError:
                break
    verify_run_cleanup(root, artifacts, plan['runs'], disposable)
    if 'delivery' not in plan:
        preserve_selected(root, path.parent, path.stem, plan['runs'])
    summary['cleanup'] = {'status': 'complete', 'removed': [r['directory'] for r, *_ in pending],
                          'removed_file_bytes': sum(r['file_bytes'] for r, *_ in pending),
                          'disk_free_change_bytes': shutil.disk_usage(artifacts).free - before}
    save_summary(path, summary)
    return path, summary['cleanup']


def candidate_inventory(folder):
    return {path.relative_to(folder).as_posix(): None if path.is_dir() else RECORDS['digest'](path)
            for path in folder.rglob('*')}


def delivery_candidate(root, name, pipeline):
    folder = root / 'dist/candidates' / name
    ignored(root, folder)
    if directory(root, folder) is None:
        raise ValueError(f'Missing delivery candidate: {name}')
    tree_bytes(folder)
    path = folder / 'candidate.json'
    checked_stat(path, stat.S_ISREG)
    candidate = RECORDS['read_record'](path)
    package = {'directory': (folder / 'package').relative_to(root).as_posix(), 'files': candidate['files']}
    if candidate['directory'] != package['directory'] or candidate['kind'] != 'candidate':
        raise ValueError(f'Candidate identity differs: {name}')
    pipeline['verify_retained'](root, package)
    return candidate, package


def verify_committed_sources(root, candidate, commit):
    if not is_commit_id(commit):
        raise ValueError('Invalid accepted commit')
    object_type = subprocess.run(['git', 'cat-file', '-t', commit], cwd=root,
                                 capture_output=True, timeout=30)
    if object_type.returncode or object_type.stdout.strip() != b'commit':
        raise ValueError(f'Accepted source SHA is not a Git commit: {commit}')
    raw = subprocess.check_output(['git', 'ls-tree', '-rz', commit], cwd=root, timeout=30)
    committed = {}
    for entry in raw.split(b'\0'):
        if entry:
            metadata, name = entry.split(b'\t', 1)
            mode, _, oid = metadata.decode().split()
            committed[name.decode()] = {'mode': mode, 'oid': oid}
    snapshot = candidate['content']
    for name in sorted(committed.keys() | snapshot.keys()):
        if committed.get(name) != snapshot.get(name):
            raise ValueError(f'Accepted source differs from {commit} at {name}')


def migrate_retention(root):
    artifacts = root / 'acceptance/artifacts'
    records = artifacts / 'accepted-versions'
    release_lock = artifacts / 'releases/release.lock'
    ignored(root, records)
    directory(root, records)
    directory(root, release_lock.parent, create=True)
    with acceptance_lock(records / '.lock'), acceptance_lock(release_lock):
        if os.path.lexists(records / '.delivery-pending.json'):
            raise ValueError('Finish the pending closure with the original tool and manifest')
        legacy_path = records / '.delivery-pair.json'
        state_path = records / '.current-delivery.json'
        if not os.path.lexists(legacy_path):
            checked_stat(state_path, stat.S_ISREG)
            return state_path
        checked_stat(legacy_path, stat.S_ISREG)
        legacy = RECORDS['read_record'](legacy_path)
        pipeline = runpy.run_path(str(Path(__file__).with_name('delivery-pipeline.py')))
        commits = {}
        for slot in ('current', 'previous'):
            package = legacy[slot]
            if package is None:
                continue
            candidate, verified = delivery_candidate(root, Path(package['directory']).parent.name, pipeline)
            if verified != package:
                raise ValueError(f'Legacy {slot} package differs from the accepted package')
            receipts = []
            for path in records.glob('release-*.json'):
                checked_stat(path, stat.S_ISREG)
                receipt = RECORDS['read_record'](path)
                if receipt.get('delivery') == package:
                    receipts.append(receipt)
            if not receipts:
                raise ValueError(f'Missing acceptance record for {package["directory"]}')
            commit = min(receipts, key=lambda receipt: receipt['accepted_at'])['commit']
            verify_committed_sources(root, candidate, commit)
            commits[slot] = commit
        state = {'current': legacy['current'], 'run_id': legacy['run_id'],
                 'target': legacy['target'], 'commit': commits['current']}
        if os.path.lexists(state_path):
            checked_stat(state_path, stat.S_ISREG)
            if RECORDS['read_record'](state_path) != state:
                raise ValueError('Existing current delivery state differs from the migrated state')
        else:
            save_summary(state_path, state)
        legacy_path.unlink()
        return state_path


def prepare_delivery(root, plan, state, pipeline):
    spec = plan['delivery']
    run_id = spec['run_id']
    artifacts = root / 'acceptance/artifacts'
    run = artifacts / 'releases' / run_id
    echo = artifacts / spec['echo']
    result = RECORDS['read_record'](run / 'result.json')
    installed = RECORDS['read_record'](run / 'installed.json')
    local = RECORDS['read_record'](run / 'local/result.json')
    endpoints = RECORDS['read_record'](run / 'endpoints.json')
    observed = RECORDS['read_record'](echo / 'result.json')
    verification = RECORDS['read_record'](echo / 'verification.json')
    selected_folder = Path(result['candidate']).resolve()
    if selected_folder.parent != root / 'dist/candidates':
        raise ValueError('Deployment candidate is outside dist/candidates')
    candidate_name = selected_folder.name
    candidate, package = delivery_candidate(root, candidate_name, pipeline)
    files = package['files']
    release = installed['release']
    if 'stand_acceptance_sha256' in spec or 'scripts/accept-installed-stand.py' in candidate['content']:
        acceptance_path = echo.parent / 'result.json'
        acceptance = RECORDS['read_record'](acceptance_path)
        android = RECORDS['read_record'](echo.parent / 'android/result.json')
        if (acceptance.get('android_mode') not in ('install-and-voice', 'upgrade-and-voice')
                or android.get('mode') != acceptance['android_mode']
                or RECORDS['digest'](echo.parent / 'android/result.json') != acceptance['evidence']['android/result.json']):
            raise ValueError('Android admission mode differs from the verified stand result')
        if (spec.get('stand_acceptance_sha256') != RECORDS['digest'](acceptance_path)
                or acceptance['status'] != 'passed' or acceptance['run_id'] != run_id
                or acceptance['files'] != files or acceptance['endpoint'] != result['target']['base_url']
                or acceptance['source_commit'] != spec.get('source_commit', local['head'])
                or acceptance['candidate_sha256'] != RECORDS['digest'](selected_folder / 'candidate.json')
                or acceptance['official_result_sha256'] != RECORDS['digest'](run / 'result.json')
                or set(acceptance['evidence']) != {'installed.json', 'endpoints.json', 'echo/result.json',
                    'echo/verification.json', 'android/result.json', 'android/probe/result.json', 'diagnostics.json'}
                or echo.name != 'echo' or any(RECORDS['digest'](echo.parent / n) != h
                                               for n, h in acceptance['evidence'].items())):
            raise ValueError('Automatic stand acceptance differs from the release')
    if (result.get('status') != 'deployed' or result.get('dispatch_attempted') is not True
            or result.get('stage') != 'public-endpoints'
            or Path(result['candidate']).resolve() != (root / package['directory']).parent
            or installed['status'] != 'passed' or installed['installer_exit'] != 0
            or installed['files'] != files or candidate['release'] != release
            or release['sha256'] != files['zenptt.apk'] or release['version_name'] != plan['version']
            or pipeline['sha'](files) != plan['build_sha256']
            or local['status'] != 'passed' or local['source_sha256'] != candidate['source_sha256']
            or not is_commit_id(local['head'])
            or set(local['selection']) != {'Server', 'Headless', 'Android', 'Web', 'Infrastructure', 'Deployment'}
            or set(local['components']) != set(local['selection'])
            or any(c['status'] != 'passed' for c in local['components'].values())
            or set(endpoints) != {'trusted_https', 'health', 'release', 'apk_hash', 'apk_range', 'web_content', 'wss_v5'}
            or not all(v is True for v in endpoints.values())):
        raise ValueError('Deployment evidence differs from the accepted package')
    binding = observed['binding']
    exchanges = observed['exchanges']
    server = urlsplit(result['target']['base_url'])
    echo_url = urlsplit(observed['endpoint'])
    if (verification['status'] != 'passed' or verification['result_sha256'] != RECORDS['digest'](echo / 'result.json')
            or observed['status'] != 'passed' or observed['mode'] != 'public-echo'
            or observed['protocol'] != 'zenptt.v5' or observed['reconnects'] != 0 or observed['close_code'] != 1000
            or server.scheme != 'https' or echo_url.scheme != 'wss' or server.netloc != echo_url.netloc
            or echo_url.path != '/ws' or not server.hostname
            or binding['commit'] != local['head'] or binding['source_sha256'] != local['source_sha256']
            or binding['release_run_id'] != run_id or binding['deployed_files'] != files
            or binding['release_result_sha256'] != RECORDS['digest'](run / 'result.json')
            or binding['endpoints_sha256'] != RECORDS['digest'](run / 'endpoints.json')
            or verification['exchanges'] != 2 or len(exchanges) != 2
            or [x['number'] for x in exchanges] != [1, 2]
            or len({x['reply_burst_id'] for x in exchanges}) != 2
            or not all(x['exact_decoded_match'] is True and is_sha256(x['reply_pcm_sha256']) for x in exchanges)):
        raise ValueError('Two successful public ECHO exchanges bound to this deployment are required')

    if state and state['target'] != server.netloc:
        raise ValueError('Acceptance belongs to a different stand')
    owner, attempts = release_attempts(root, run_id)
    entries = {entry['directory']: entry for entry in plan['runs']}
    if any('releases/' + n not in entries for n in attempts):
        raise ValueError('The closure omits a registered release attempt')
    linked_runs = direct_runs(root, attempts)
    if linked_runs - entries.keys():
        raise ValueError(f'The closure omits registered direct tests: {sorted(linked_runs - entries.keys())}')
    for name in entries:
        direct = DIRECT_RUN.fullmatch(name)
        if direct and direct['attempt'] and name not in linked_runs:
            raise ValueError(f'Direct test belongs to another release: {name}')
    if owner:
        for entry in plan['runs']:
            path = Path(entry['directory'])
            if path.parent == Path('releases') and path.name not in attempts:
                marker = artifacts / path / 'release-id.json'
                if marker.exists():
                    raise ValueError('Closure includes an attempt owned by another release')
    current = state.get('current')
    retire = set(spec.get('retire_candidates', []))
    source_commit = spec.get('source_commit', local['head'])
    verify_committed_sources(root, candidate, source_commit)
    package_commit = source_commit
    replaced = None
    if current:
        if run_id <= state['run_id']:
            raise ValueError('Stale deployment')
        if files == current['files']:
            if package != current and candidate_name == run_id:
                retire.add(candidate_name)
            package = current
            package_commit = state['commit']
        else:
            replaced = Path(current['directory']).parent.name
            retire.add(replaced)

    next_state = {'current': package, 'run_id': run_id, 'target': server.netloc, 'commit': package_commit}
    protected = {Path(package['directory']).parent.name.casefold()}
    if any(n.casefold() in protected for n in retire) or len({n.casefold() for n in retire}) != len(retire):
        raise ValueError('Retirement overlaps protected or duplicate candidate')
    for entry in plan['runs']:
        relative = Path(entry['directory'])
        if (entry['disposition'] == 'retire' and relative.parent == Path('releases')
                and re.fullmatch(r'[0-9]{14}-[a-f0-9]{12}', relative.name)
                and relative.name not in protected
                and (root / 'dist/candidates' / relative.name / 'candidate.json').is_file()):
            retire.add(relative.name)
    removals = []
    for name in sorted(retire):
        folder = root / 'dist/candidates' / name
        directory(root, folder)
        ignored(root, folder)
        tree_bytes(folder)
        if name in attempts and name in spec.get('retire_candidates', []) and not (folder / 'candidate.json').exists():
            obsolete_candidate, obsolete = None, None  # Reviewed, incomplete build owned by this attempt.
        else:
            obsolete_candidate, obsolete = delivery_candidate(root, name, pipeline)
        if name == replaced:
            if obsolete != current:
                raise ValueError('Former accepted bytes changed before retirement')
            verify_committed_sources(root, obsolete_candidate, state['commit'])
        if {p.name for p in folder.iterdir()} - {'package', 'inputs.json', 'candidate.json', 'build.log', 'retained.json', 'android-apks.json'}:
            raise ValueError(f'Unreviewed files in candidate {name}')
        for child in folder.iterdir():
            if child.name != 'package':
                checked_stat(child, stat.S_ISREG)
        removals.append({'directory': name, 'directory_identity': directory(root, folder),
                         'candidate_files': candidate_inventory(folder),
                         'file_bytes': tree_bytes(folder)})
    pipeline['verify_retained'](root, package)
    receipt = {'version': plan['version'], 'version_code': release['version_code'], 'commit': source_commit,
               'tested_head': local['head'],
               'source_sha256': local['source_sha256'], 'build_sha256': plan['build_sha256'],
               'accepted_at': datetime.now(timezone.utc).isoformat(), 'run_id': run_id,
               'delivery': package, 'summary': plan['summary'], 'local': local['components'],
               'deployed': True, 'target': server.netloc, 'timing_passed': True, 'endpoints': endpoints, 'echo_pcm_sha256': [x['reply_pcm_sha256'] for x in exchanges]}
    if 'stand_acceptance_sha256' in spec:
        receipt['stand_acceptance_sha256'] = spec['stand_acceptance_sha256']
    if owner:
        receipt['release_id'] = owner
        receipt['attempts'] = attempts
    for n in attempts:
        entry = entries['releases/' + n]
        if owner:
            path = artifacts / entry['directory'] / 'result.json'
            checked_stat(path, stat.S_ISREG)
            reported = RECORDS['read_record'](path)
            if (reported.get('status') not in ('deployed', 'passed', 'local-passed', 'failed')
                    or reported.get('keep_running') or reported.get('execution_complete') is False):
                raise ValueError(f'Attempt requires terminal execution evidence: {n}')
            if (reported['status'] == 'failed' and entry['disposition'] == 'retire' and
                    entry.get('keep_files', {}).get('result.json') != RECORDS['digest'](path)):
                raise ValueError(f'Preserve the original failed result when retiring attempt {n}')
        earlier_job = artifacts / entry['directory'] / 'stand-job.json'
        if n != run_id and earlier_job.exists():
            if entry['disposition'] != 'retain':
                raise ValueError('Retain the reconciled earlier stand job and its receipts with a reason')
            receipt.setdefault('retained_stand_jobs', {})[n] = {
                'target': RECORDS['read_record'](earlier_job), 'reason': entry['reason']}
        if ((root / 'dist/candidates' / n).exists() and n.casefold() not in protected and n not in retire
                and entry['disposition'] != 'retain'):
            raise ValueError(f'Incomplete candidate needs explicit review: {n}')
    protected_candidate, _ = delivery_candidate(root, Path(package['directory']).parent.name, pipeline)
    dependencies = set()
    for key in ('inputs', 'provenance'):
        if key in protected_candidate:
            name = protected_candidate[key]
            dependencies.add(name)
            if (root / name).is_file():
                bound = RECORDS['read_record'](root / name)
                if key == 'provenance':
                    dependencies.update(apk['path'] for apk in bound['artifacts'].values())
                else:
                    dependencies.update(bound['artifacts'])
                    dependencies.update(bound.get('local_only', {}))
    removed_dirs = [artifacts / e['directory'] for e in entries.values() if e['disposition'] == 'retire']
    removed_dirs.extend(root / 'dist/candidates' / n for n in retire)
    for path in dependencies:
        if any((root / path).resolve().is_relative_to(folder) for folder in removed_dirs):
            raise ValueError(f'Retirement would break retained candidate input: {path}')
    return next_state, removals, receipt


def check_stand_access(target, key):
    if not re.fullmatch(r'root@[A-Za-z0-9][A-Za-z0-9.-]*', target) or not re.fullmatch(r'SHA256:[A-Za-z0-9+/]{43}', key):
        raise ValueError('Expected the recorded root SSH target and a trusted SHA256 fingerprint')


def stand_request(target, key, payload):
    check_stand_access(target, key)
    encoded = base64.b64encode(json.dumps(payload).encode()).decode('ascii')
    helper = Path(__file__).with_name('retire-stand-job.py')
    response = subprocess.run(['plink', '-batch', '-agent', '-hostkey', key, '-ssh', target, 'python3 -B - ' + encoded],
                              input=helper.read_bytes(), capture_output=True, timeout=240)
    if response.returncode:
        raise ValueError('Stand retirement failed: ' + response.stderr.decode(errors='replace')[-1500:])
    return RECORDS['parse_record'](response.stdout.decode())


def check_public_after_retirement(root, work, records, run_id):
    profile = records.parent / 'releases' / run_id / 'https-target.json'
    if RECORDS['read_record'](profile) != {'base_url': 'https://' + work['receipt']['target']}:
        raise ValueError('Public probe target differs from the accepted origin')
    check = subprocess.run([sys.executable, '-B', str(Path(__file__).with_name('deployment-probes.py')),
                            '--profile', str(profile), '--package', str(root / work['next_state']['current']['directory'])],
                           check=True, capture_output=True, timeout=300)
    endpoints = RECORDS['parse_record'](check.stdout.decode())
    if endpoints != work['receipt']['endpoints']:
        raise ValueError('Public observations after remote cleanup differ')
    return endpoints


def docker_records(root, folder):
    owners = {}
    for path in folder.rglob('docker-ownership.json'):
        directory(root, path.parent)
        checked_stat(path, stat.S_ISREG)
        owners[path.relative_to(folder).as_posix()] = RECORDS['digest'](path)
    return owners


def release_cache_successor(artifacts, plan, attempts, entry, name, state):
    final = plan['delivery']['run_id']
    relative = Path(entry['directory'])
    owner = 'buildkit/docker-ownership.json'
    if (name != owner or relative.parent != Path('releases') or final not in attempts
            or relative.name not in attempts[:attempts.index(final)]
            or state.get('job') != 'zenptt-cache-' + relative.name):
        return None
    accepted = next(item for item in plan['runs'] if item['directory'] == 'releases/' + final)
    if owner not in accepted.get('docker_owners', {}):
        return None
    path = artifacts / accepted['directory'] / owner
    if RECORDS['digest'](path) != accepted['docker_owners'][owner]:
        raise ValueError('Accepted release cache ownership differs')
    later = RECORDS['read_record'](path)
    if later.get('job') != 'zenptt-cache-' + final:
        raise ValueError('Unexpected accepted release cache owner')
    return later


def close_delivery(root, manifest, plan, manifest_hash, transaction, *, stand_key=None):
    pipeline = runpy.run_path(str(Path(__file__).with_name('delivery-pipeline.py')))
    records = transaction.parent
    state_path = records / '.current-delivery.json'
    if os.path.lexists(records / '.delivery-pair.json'):
        raise ValueError('Migrate the accepted delivery state first using --migrate-retention')
    compact = records / ('release-' + plan['version'] + '-' + plan['build_sha256'] + '.json')
    disposable = records.parent / 'disposable/acceptance' / plan['delivery']['run_id']
    if os.path.lexists(transaction):
        checked_stat(transaction, stat.S_ISREG)
        work = RECORDS['read_record'](transaction)
        if 'next_state' not in work:
            raise ValueError('Finish the pending closure with the original tool and manifest')
        if work['manifest_sha256'] != manifest_hash:
            raise ValueError('Resume the pending delivery closure with its original manifest')
    else:
        if os.path.lexists(compact):
            checked_stat(compact, stat.S_ISREG)
            prior = RECORDS['read_record'](compact)
            if prior['manifest_sha256'] == manifest_hash:
                if prior['cleanup']['status'] != 'complete':
                    raise ValueError('Missing pending delivery closure journal')
                if stand_key and prior.get('stand_cleanup', {}).get('status') != 'removed':
                    raise ValueError('The completed historical closure has no stand retirement receipt')
                return compact, prior['cleanup']
        state = {}
        if os.path.lexists(state_path):
            checked_stat(state_path, stat.S_ISREG)
            state = RECORDS['read_record'](state_path)
        runs = [snapshot_run(root, entry, records.parent / entry['directory']) for entry in plan['runs']]
        next_state, removals, receipt = prepare_delivery(root, plan, state, pipeline)
        spec = plan['delivery']
        run = records.parent / 'releases' / spec['run_id']
        stand = None
        if receipt.get('release_id') and not (run / 'stand-job.json').is_file():
            raise ValueError('Missing pre-dispatch stand job for the registered deployment')
        if (run / 'stand-job.json').exists() or stand_key:
            target = RECORDS['read_record'](run / 'result.json')['target']
            if (run / 'stand-job.json').exists() and RECORDS['read_record'](run / 'stand-job.json') != target:
                raise ValueError('Stand job differs from the pre-dispatch record')
            if 'retain_stand' in spec:
                entry = next(e for e in plan['runs'] if e['directory'] == 'releases/' + spec['run_id'])
                receipts = {'result.json', 'installed.json', 'installer.log', 'stand-job.json'}
                if stand_key or (entry['disposition'] != 'retain' and not receipts <= entry.get('keep_files', {}).keys()):
                    raise ValueError('Retain the stand receipt with its job, or authorize retirement')
                receipt['stand_cleanup'] = {'status': 'retained', 'reason': spec['retain_stand'], 'unit': target['unit']}
            else:
                if not stand_key:
                    raise ValueError('Use --retire-stand HOST_KEY for authorized cleanup, or review retain_stand')
                check_stand_access(target['ssh'], stand_key)
                if (target['unit'] != 'zenptt-release-' + spec['run_id'] or
                        target['directory'] != '/opt/zenptt/.deliveries/' + spec['run_id']):
                    raise ValueError('Stand unit or staging path differs from the deployment')
                stand = {'ssh': target['ssh'], 'key': stand_key, 'run_id': spec['run_id'],
                         'installed': RECORDS['read_record'](run / 'installed.json')}
                if RECORDS['read_record'](run / 'https-target.json') != {'base_url': target['base_url']}:
                    raise ValueError('Stand cleanup needs the verified public probe profile')
        for entry in plan['runs']:
            folder = records.parent / entry['directory']
            if 'result_sha256' in entry and RECORDS['read_record'](folder / 'result.json').get('buildkit_owner'):
                if 'buildkit/docker-ownership.json' not in entry.get('docker_owners', {}):
                    raise ValueError('Missing registered release cache observation')
            for name, digest in entry.get('keep_files', {}).items():
                source = folder / name
                directory(root, source.parent)
                checked_stat(source, stat.S_ISREG)
                if RECORDS['digest'](source) != digest:
                    raise ValueError(f'Selected evidence changed: {name}')
            if docker_records(root, folder) != entry.get('docker_owners', {}):
                raise ValueError(f'Unreviewed Docker ownership in {folder}')
            for name in entry.get('docker_owners', {}):
                state_record = RECORDS['read_record'](folder / name)
                job = state_record.get('project') or state_record.get('job', '')
                attempt_ids = receipt.get('attempts', [spec['run_id']])
                if (not any(n in job for n in attempt_ids) or not re.fullmatch('[a-z0-9][a-z0-9_-]+', job)
                        or any(not tag.startswith(job + '-') and tag != job + ':latest' for tag in state_record['tags'])
                        or Path(state_record['cwd']).resolve() != root and
                        not Path(state_record['cwd']).resolve().is_relative_to(folder)):
                    raise ValueError('Deferred Docker job must identify its release attempt and working directory')
                if set(state_record.get('images', {})) != set(state_record['tags']):
                    raise ValueError('Bind deferred Docker image IDs before closing the release')
                if 'buildkit' in state_record:
                    lifecycle = runpy.run_path(str(Path(__file__).with_name('test-run.py')))
                    lifecycle['reviewed_cache'](state_record)
                    lifecycle['load_ownership'](folder / name)
                    successor = release_cache_successor(records.parent, plan, attempt_ids, entry, name, state_record)
                    lifecycle['check_protected'](state_record, successor=successor)
                    lifecycle['verify_cache_owner'](state_record)
        for run in plan['runs']:
            if run['disposition'] == 'retire' and manifest.is_relative_to(records.parent / run['directory']):
                raise ValueError('Acceptance manifest is inside a retirement target')
        if any(manifest.is_relative_to(root / 'dist/candidates' / item['directory']) for item in removals):
            raise ValueError('Acceptance manifest is inside a candidate to retire')
        retire_published_apks(root, plan['delivery'], next_state['current'], remove=False)
        work = {'manifest_sha256': manifest_hash, 'next_state': next_state, 'removals': removals, 'receipt': receipt,
                'runs': runs, 'cleanup': {'status': 'pending'}, 'stand': stand}
        scratch = registered_scratch(root, receipt.get('attempts', [spec['run_id']]))
        if scratch:
            receipt['external_scratch'] = scratch
        save_summary(transaction, work)

    preserve_selected(root, records, plan['delivery']['run_id'], plan['runs'])
    kept = [{k: entry[k] for k in ('directory', 'disposition', 'reason', 'keep_files') if k in entry}
            for entry in plan['runs'] if entry['disposition'] == 'retain' or entry.get('keep_files')]
    if kept:
        work['receipt']['retention'] = kept
    stand = work.get('stand')
    if stand and work['receipt'].get('stand_cleanup', {}).get('status') != 'removed':
        if stand_key != stand['key']:
            raise ValueError('Resume with --retire-stand and the same trusted fingerprint')
        request = {'run_id': stand['run_id'], 'installed': stand['installed']}
        if 'prepared' not in stand:
            stand['prepared'] = stand_request(stand['ssh'], stand_key, request)
            save_summary(transaction, work)
        observed = stand_request(stand['ssh'], stand_key, dict(request, prepared=stand['prepared']))
        if observed.get('status') != 'removed' or observed.get('services') != stand['prepared']['services']:
            raise ValueError('Incomplete remote retirement receipt')
        endpoints = check_public_after_retirement(root, work, records, stand['run_id'])
        work['receipt']['stand_cleanup'] = dict(observed, finalizer=stand['prepared']['finalizer'], endpoints=endpoints)
        save_summary(transaction, work)
    if not work.get('docker_finished'):
        for entry in plan['runs']:
            for name, digest in entry.get('docker_owners', {}).items():
                path = records.parent / entry['directory'] / name
                directory(root, path.parent)
                checked_stat(path, stat.S_ISREG)
                if RECORDS['digest'](path) != digest:
                    raise ValueError('Docker ownership changed during closure')
                lifecycle = runpy.run_path(str(Path(__file__).with_name('test-run.py')))
                state_record = RECORDS['read_record'](path)
                successor = release_cache_successor(records.parent, plan, work['receipt'].get('attempts', []),
                                                    entry, name, state_record)
                cache_outcome = lifecycle['cleanup'](path, keep_record=True, successor=successor)
                work['receipt'].setdefault('docker_cleanup', {})[entry['directory'] + '/' + name] = {
                    'engine': state_record['engine'], 'images': state_record.get('images', {}),
                    'status': 'complete' if cache_outcome is not None else 'removed'}
                if 'buildkit' in state_record:
                    cache = state_record['buildkit']
                    work['receipt']['docker_cleanup'][entry['directory'] + '/' + name]['buildkit'] = {
                        **{k: v for k, v in cache.items() if k not in ('baseline', 'initial_refs')},
                        'outcome': cache_outcome}
        work['docker_finished'] = True
        save_summary(transaction, work)

    if not work.get('web_pins_retired'):
        owners = work['receipt'].get('docker_cleanup', {})
        for entry in plan['runs']:
            for name, digest in entry.get('docker_owners', {}).items():
                cache = owners[entry['directory'] + '/' + name].get('buildkit', {})
                proof = (cache.get('outcome') or {}).get('web_pin')
                if proof:
                    path = records.parent / entry['directory'] / name
                    if RECORDS['digest'](path) != digest:
                        raise ValueError('Web image pin ownership changed')
                    lifecycle = runpy.run_path(str(Path(__file__).with_name('test-run.py')))
                    lifecycle['retire_web_pin'](RECORDS['read_record'](path), proof)
        work['web_pins_retired'] = True
        save_summary(transaction, work)

    package = work['next_state']['current']
    if directory(root, root / package['directory']) is None:
        raise ValueError('Protected package is missing')
    package_path = pipeline['verify_retained'](root, package)
    manifest_copy = package_path.parent / 'retained.json'
    if os.path.lexists(manifest_copy):
        checked_stat(manifest_copy, stat.S_ISREG)
        if RECORDS['read_record'](manifest_copy) != {'delivery': package}:
            raise ValueError('Retained package manifest differs')
    else:
        save_summary(manifest_copy, {'delivery': package})
    save_summary(compact, {**work['receipt'], 'manifest_sha256': manifest_hash, 'cleanup': {'status': 'pending'}})
    save_summary(state_path, work['next_state'])
    verify_scratch_absent(root, work['receipt'].get('external_scratch', {}))
    _, cleanup = close_runs(root, manifest, plan, manifest_hash, transaction, disposable / 'runs')
    for entry in plan['runs']:
        if entry['disposition'] == 'retain':
            folder = records.parent / entry['directory']
            if directory(root, folder) is None:
                raise ValueError(f'Retained run disappeared: {folder}')
            if 'result_sha256' in entry:
                read_result(entry, folder)
            for name, digest in entry.get('docker_owners', {}).items():
                path = folder / name
                directory(root, path.parent)
                if os.path.lexists(path):
                    checked_stat(path, stat.S_ISREG)
                    if RECORDS['digest'](path) != digest:
                        raise ValueError(f'Retained Docker receipt changed: {path}')
                    path.unlink()
    for item in work['removals']:
        name = item['directory']
        if (not re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9._-]*[a-zA-Z0-9_-])?', name)
                or name.casefold() == package_path.parent.name.casefold()):
            raise ValueError('Invalid pending candidate retirement target')
        source = root / 'dist/candidates' / name
        staged = disposable / 'candidates' / name
        current = retirement_location(root, source, staged, item)
        if current == source:
            directory(root, staged.parent, create=True)
            if retirement_location(root, source, staged, item) != source:
                raise ValueError('Candidate changed before staging')
            source.rename(staged)
            current = retirement_location(root, source, staged, item)
        if current == staged:
            shutil.rmtree(staged)
        if os.path.lexists(source) or os.path.lexists(staged):
            raise ValueError(f'Retired candidate still present: {name}')
    retire_published_apks(root, plan['delivery'], package, remove=True)
    if RECORDS['read_record'](state_path) != work['next_state']:
        raise ValueError('Current delivery changed during retirement')
    pipeline['verify_retained'](root, package)
    verify_scratch_absent(root, work['receipt'].get('external_scratch', {}))
    verify_run_cleanup(root, records.parent, plan['runs'], disposable / 'runs')
    preserve_selected(root, records, plan['delivery']['run_id'], plan['runs'])
    save_summary(compact, {**work['receipt'], 'manifest_sha256': manifest_hash,
                           'cleanup': {'status': 'complete', 'removed_runs': len(cleanup['removed']),
                                       'removed_candidates': len(work['removals'])}})
    for folder in (disposable / 'candidates', disposable / 'runs', disposable):
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
    transaction.unlink()
    return compact, RECORDS['read_record'](compact)['cleanup']


def retire_published_apks(root, spec, package, *, remove):
    selected = spec.get('retire_published_apks', {})
    if not selected:
        return
    store = root / 'server/releases'
    if directory(root, store) is None:
        raise ValueError('Local release directory is missing')
    active = RECORDS['read_record'](store / 'release.json')
    protected = {package['files']['zenptt.apk'], active['sha256']}
    for name, digest in selected.items():
        if digest.lower() in protected or name == f"zenptt-{active['version_code']}.apk":
            raise ValueError('Selected APK is the active local or accepted APK')
        path = store / name
        if remove and not os.path.lexists(path):
            continue
        ignored(root, path)
        checked_stat(path, stat.S_ISREG)
        if RECORDS['digest'](path) != digest.lower():
            raise ValueError('Reviewed local APK hash differs')
        if remove:
            path.unlink()


def prepare_manifest(root, path, run_id, echo):
    """Write an editable closure plan without replacing an existing plan."""
    spec = {'run_id': run_id, 'echo': echo}
    names = ['releases/' + run_id, echo]
    plan = {'version': 'placeholder', 'build_sha256': '0' * 64, 'delivery': spec,
            'summary': 'Local checks, exact install/update, software timing, public endpoints and both ECHO exchanges passed.',
            'runs': [{'directory': n, 'disposition': 'retire', 'result_sha256': '0' * 64} for n in names]}
    load_plan(json.dumps(plan).encode())  # Validate paths before reading user-selected results.
    artifacts = root / 'acceptance/artifacts'
    acceptance = (artifacts / echo).parent / 'result.json'
    if Path(echo).name == 'echo' and acceptance.is_file():
        spec['stand_acceptance_sha256'] = RECORDS['digest'](acceptance)
        spec['source_commit'] = RECORDS['read_record'](acceptance)['source_commit']
        installed_run = artifacts / names[0]
        plan['runs'][0].update(reason='Preserve the deployed inputs for unattended stand acceptance.',
                               keep_files={name: RECORDS['digest'](installed_run / name) for name in
                                           ('result.json', 'installed.json', 'local/result.json',
                                            'endpoints.json', 'https-target.json')})
    for entry in plan['runs']:
        folder = artifacts / entry['directory']
        if directory(root, folder) is None:
            raise ValueError(f'Missing run directory: {folder}')
        checked_stat(folder / 'result.json', stat.S_ISREG)
        entry['result_sha256'] = RECORDS['digest'](folder / 'result.json')
    _, attempts = release_attempts(root, run_id)
    for attempt in attempts:
        if attempt != run_id:
            folder = artifacts / 'releases' / attempt
            entry = {'directory': 'releases/' + attempt, 'disposition': 'retain',
                     'reason': 'Earlier attempt awaiting review of original diagnostics.'}
            if (folder / 'result.json').is_file():
                report_path = folder / 'result.json'
                entry['result_sha256'] = RECORDS['digest'](report_path)
                report = RECORDS['read_record'](report_path)
                if report.get('status') in ('failed', 'passed', 'local-passed'):
                    entry.update(disposition='retire')
                    entry.pop('reason')
                    if report['status'] == 'failed':
                        entry['reason'] = ''  # Reviewer records the resolution before applying the plan.
                        keep = {'result.json': entry['result_sha256']}
                        if report.get('log'):
                            log = Path(report['log']).resolve()
                            if log.is_relative_to(folder) and log.is_file():
                                keep[log.relative_to(folder).as_posix()] = RECORDS['digest'](log)
                        web_failure = folder / 'local/web-gate-failure.zip'
                        if web_failure.is_file():
                            keep['local/web-gate-failure.zip'] = RECORDS['digest'](web_failure)
                        entry['keep_files'] = keep
            plan['runs'].append(entry)
    for name in sorted(direct_runs(root, attempts)):
        folder = artifacts / name
        directory(root, folder)
        result = folder / 'result.json'
        checked_stat(result, stat.S_ISREG)
        report = RECORDS['read_record'](result)
        entry = {'directory': name, 'disposition': 'retire', 'result_sha256': RECORDS['digest'](result)}
        if report['status'] == 'failed':
            entry['reason'] = ''  # Reviewer records the resolution before applying the plan.
            keep = {'result.json': entry['result_sha256']}
            log = folder / 'command.log'
            if os.path.lexists(log):
                checked_stat(log, stat.S_ISREG)
                keep[log.name] = RECORDS['digest'](log)
            entry['keep_files'] = keep
        plan['runs'].append(entry)
    for entry in plan['runs']:
        owners = docker_records(root, artifacts / entry['directory'])
        if owners:
            entry['docker_owners'] = owners
    installed = RECORDS['read_record'](artifacts / names[0] / 'installed.json')
    plan.update(version=installed['release']['version_name'],
                build_sha256=hashlib.sha256(RECORDS['canonical'](installed['files'])).hexdigest())
    with path.open('x', encoding='utf-8') as output:
        json.dump(plan, output, indent=2)
        output.write('\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path, nargs='?', help='Reviewed version acceptance manifest (JSON)')
    parser.add_argument('--prepare-delivery', nargs=2, metavar=('RUN_ID', 'ECHO_DIRECTORY'),
                        help='Write a draft local closure manifest after the public ECHO check')
    parser.add_argument('--migrate-retention', action='store_true', help='Convert the legacy local delivery state')
    parser.add_argument('--retire-stand', metavar='HOST_KEY', help='Authorize retirement of this completed stand job')
    args = parser.parse_args()
    if args.migrate_retention == (args.manifest is not None) or (args.migrate_retention and args.prepare_delivery):
        parser.error('Choose a manifest or --migrate-retention')
    if args.retire_stand and (args.migrate_retention or args.prepare_delivery):
        parser.error('--retire-stand applies a reviewed delivery manifest')
    try:
        if args.migrate_retention:
            print(f'Current delivery state: {migrate_retention(ROOT)}')
            return 0
        if args.prepare_delivery:
            prepare_manifest(ROOT, args.manifest, *args.prepare_delivery)
            print(f'Review the closure manifest: {args.manifest}')
            return 0
        if args.retire_stand:
            spec = load_plan(args.manifest.read_bytes()).get('delivery')
            if not spec or 'retain_stand' in spec:
                raise ValueError('--retire-stand requires a reviewed delivery manifest that permits retirement')
        path, cleanup = close_acceptance(ROOT, args.manifest, stand_key=args.retire_stand)
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f'Acceptance closure failed: {error}', file=sys.stderr)
        return 1
    print(f'Acceptance summary: {path}')
    if 'removed_runs' in cleanup:
        print(f"Retired {cleanup['removed_runs']} runs and {cleanup['removed_candidates']} candidates")
        return 0
    print(f'Removed runs: {len(cleanup["removed"])}; file bytes: {cleanup["removed_file_bytes"]}; '
          f'free-space change during cleanup: {cleanup["disk_free_change_bytes"]} bytes')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
