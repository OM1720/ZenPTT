"""Own transient test outputs and Docker resources created by one run."""

import argparse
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
import uuid


WEB_BUILD_TAG = 'zenptt-web-build:latest'


def now():
    return datetime.now(timezone.utc).isoformat()


def write(path, value):
    scratch = path.with_name('.' + uuid.uuid4().hex + '.json')
    try:
        with scratch.open('x', encoding='utf-8') as stream:
            json.dump(value, stream, indent=2, ensure_ascii=False)
            stream.write('\n')
        scratch.replace(path)
    finally:
        scratch.unlink(missing_ok=True)


def prune(directory, keep=('result.json',)):
    """Only call after all readers finish, with a freshly created run root."""
    for path in directory.iterdir():
        if path.name in keep:
            continue
        attributes = getattr(path.lstat(), 'st_file_attributes', 0)
        junction = path.is_dir() and not path.is_symlink() and attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        if path.is_dir() and not path.is_symlink() and not junction:
            if not path.resolve().is_relative_to(directory.resolve()):
                raise ValueError(f'Run output escaped its directory: {path}')
            shutil.rmtree(path)
        else:
            path.unlink() if not junction else path.rmdir()
    remaining = [str(path) for path in directory.iterdir() if path.name not in keep]
    if remaining:
        raise ValueError(f'Test output still exists: {remaining}')


def docker(*args, cwd):
    executable = shutil.which('docker')
    if not executable:
        raise FileNotFoundError('Docker executable is unavailable')
    return subprocess.run([executable, *args], cwd=cwd, timeout=30, check=True,
                          capture_output=True, text=True, encoding='utf-8', errors='replace')


def ids(kind, cwd, *filters):
    command = ('ls', '-aq') if kind == 'container' else ('ls', '-q')
    full_id = () if kind == 'volume' else ('--no-trunc',)
    return set(docker(kind, *command, *full_id, *filters, cwd=cwd).stdout.split())


def tagged_images(cwd):
    lines = docker('image', 'ls', '--no-trunc', '--format', '{{json .}}', cwd=cwd).stdout.splitlines()
    rows = (json.loads(line) for line in lines)
    return {f"{row['Repository']}:{row['Tag']}": row['ID']
            for row in rows if row['Tag'] != '<none>'}


def prepare(path, cwd, project, compose):
    if path.exists():
        raise ValueError(f'Ownership record already exists: {path}')
    config = json.loads(docker(*compose, 'config', '--format', 'json', cwd=cwd).stdout)
    if config['name'] != project:
        raise ValueError('Compose configuration resolved to a different project')
    label = ('--filter', f'label=com.docker.compose.project={project}')
    for kind in ('container', 'network', 'volume'):
        if ids(kind, cwd, *label):
            raise ValueError(f'Test project is occupied by a {kind}: {project}')
    names = {}
    for kind in ('network', 'volume'):
        names[kind] = sorted(item['name'] for item in config.get(kind + 's', {}).values()
                             if not item.get('external'))
        if kind == 'volume':
            occupied = ids(kind, cwd).intersection(names[kind])
        else:
            existing = docker('network', 'ls', '--format', '{{.Name}}', cwd=cwd).stdout.split()
            occupied = set(existing).intersection(names[kind])
        if occupied:
            raise ValueError(f'Test project has existing {kind} names: {sorted(occupied)}')
    tags = sorted(f'{project}-{service}:latest' for service, config in config['services'].items()
                  if 'build' in config and 'image' not in config)
    if set(tags).intersection(tagged_images(cwd)):
        raise ValueError(f'Test project has existing build tags: {project}')
    write(path, dict(cwd=str(cwd), project=project, tags=tags, names=names,
                     engine=docker('info', '--format', '{{.ID}}', cwd=cwd).stdout.strip()))


def prepare_named(path, cwd, job, tags):
    images = tagged_images(cwd)
    if path.exists() or set(tags).intersection(images) or ids(
            'container', cwd, '--filter', f'label=org.zenptt.test.run={job}'):
        raise ValueError(f'Test resource identity is already occupied: {job}')
    write(path, dict(cwd=str(cwd), job=job, tags=tags, names={'volume': []},
                     engine=docker('info', '--format', '{{.ID}}', cwd=cwd).stdout.strip()))


def load_ownership(path):
    state = json.loads(path.read_bytes())
    engine = docker('info', '--format', '{{.ID}}', cwd=state['cwd']).stdout.strip()
    if engine != state.get('engine'):
        raise ValueError(f'The Docker Engine differs from the recorded owner: {path}')
    return state


def bind_images(path):
    """Freeze the immutable IDs of temporary tags being handed to a later consumer."""
    state = load_ownership(path)
    tags = tagged_images(state['cwd'])
    images = {tag: tags[tag] for tag in state['tags']}
    if 'images' in state and images != state['images']:
        raise ValueError('Owned Docker tags changed since capture')
    write(path, dict(state, images=images))


def image_identity(cwd, tag):
    row, = json.loads(docker('image', 'inspect', tag, cwd=cwd).stdout)
    return {'id': row['Id'], 'layers': row['RootFS']['Layers']}


def release_web_pin(state):
    job = state.get('job', '')
    cache = state.get('buildkit', {})
    if (re.fullmatch(r'zenptt-cache-\d{14}-[a-f0-9]{12}', job)
            and cache.get('mode') == 'shared' and cache.get('driver') == 'docker'
            and WEB_BUILD_TAG in cache.get('protected', {})):
        return job + '-web-protection:latest'
    return None


def builders(cwd):
    rows = docker('buildx', 'ls', '--format', '{{json .}}', cwd=cwd).stdout
    return {b['Name']: b for b in map(json.loads, rows.splitlines())}


def cache_records(cwd, builder, *filters):
    rows = docker('buildx', 'du', '--builder', builder, *filters, '--format', '{{json .}}', cwd=cwd).stdout
    return {r['ID']: r for r in map(json.loads, rows.splitlines())}


def build_refs(cwd, builder):
    rows = docker('buildx', 'history', 'ls', '--builder', builder, '--format', '{{json .}}', cwd=cwd).stdout
    return sorted({r['ref'] for r in map(json.loads, rows.splitlines())})


def start_cache(path, *, shared=False, protect=(), shared_builder=None):
    state = load_ownership(path)
    cwd = state['cwd']
    if 'buildkit' in state or set(protect).intersection(state['tags']):
        raise ValueError('Occupied cache ownership or protected output tag')
    protected = {tag: image_identity(cwd, tag) for tag in protect}
    context = docker('context', 'show', cwd=cwd).stdout.strip()
    if docker('--context', context, 'info', '--format', '{{.ID}}', cwd=cwd).stdout.strip() != state['engine']:
        raise ValueError('Builder endpoint and resource owner use different Docker engines')
    existing = builders(cwd)
    if shared:
        builder = shared_builder or context
        selected = existing[builder]
        node, = selected['Nodes']
        if (node['Endpoint'] != context or not node.get('IDs')
                or not shared_builder and selected['Driver'] != 'docker'):
            raise ValueError('Expected a running BuildKit worker on the current Docker context')
        cache = dict(mode='shared', builder=builder, driver=selected['Driver'], worker=node['IDs'],
                     baseline=sorted(cache_records(cwd, builder)), initial_refs=build_refs(cwd, builder), protected=protected)
    else:
        builder = 'zenptt-cache-' + uuid.uuid4().hex
        node = 'zenptt-node-' + uuid.uuid4().hex
        cache = dict(mode='private', builder=builder, node=node, endpoint=context, protected=protected)
        if builder in existing or private_resources(cwd, node):
            raise ValueError('Private builder resources already exist')
    write(path, dict(state, buildkit=cache))
    if not shared:
        docker('buildx', 'create', '--driver', 'docker-container', '--driver-opt', 'default-load=true',
               '--name', builder, '--node', node, context, cwd=cwd)
    return cache['builder']


def private_resources(cwd, node):
    name = 'buildx_buildkit_' + node
    return (ids('container', cwd, '--filter', 'name=^/' + name + '$')
            or ids('volume', cwd, '--filter', 'name=^' + name + '_state$'))


def check_worker(cwd, cache):
    native = builders(cwd).get(cache['builder'], {})
    if native.get('Driver') != cache['driver'] or [n.get('IDs') for n in native.get('Nodes', [])] != [cache['worker']]:
        raise ValueError('BuildKit worker identity changed')


def select_builder(path, protect=(), *, compose=False):
    """Choose the registered native release worker or reserve a disposable worker."""
    parent = os.environ.get('ZENPTT_RELEASE_CACHE_OWNER')
    if not parent:
        return start_cache(path, protect=protect)
    owner = load_ownership(Path(parent))
    cache = owner['buildkit']
    if cache['mode'] != 'shared' or 'records' in cache or owner['engine'] != load_ownership(path)['engine']:
        raise ValueError('Expected an open release cache observation')
    check_worker(owner['cwd'], cache)
    if compose and cache['driver'] == 'docker':
        # Compose exports the resolved DOCKER_HOST to its Buildx subprocess.
        # The verified native daemon then appears as the default context there.
        return 'default'
    return cache['builder']


def seal_cache(path, protect=()):
    state = load_ownership(path)
    cache = state['buildkit']
    if cache['mode'] != 'shared' or 'records' in cache or set(protect).intersection(state['tags']):
        raise ValueError('Expected an open native cache observation')
    cwd, builder = state['cwd'], cache['builder']
    check_worker(cwd, cache)
    live = cache_records(cwd, builder)
    cache['records'] = {i: {'created': live[i]['CreatedAt'], 'description': live[i]['Description'],
                            'parents': live[i]['Parents'] or [], 'size': live[i]['Size'], 'shared': live[i]['Shared'],
                            'decision': 'unresolved'} for i in sorted(live.keys() - set(cache['baseline']))}
    cache['build_refs'] = sorted(set(build_refs(cwd, builder)) - set(cache['initial_refs']))
    for tag in protect:
        cache['protected'].setdefault(tag, image_identity(cwd, tag))
    pin = release_web_pin(state) if WEB_BUILD_TAG in protect else None
    if pin:
        if pin in tagged_images(cwd):
            raise ValueError(f'Occupied release image protection tag: {pin}')
        cache['web_pin'] = pin
    write(path, state)
    if pin:
        # Publish the reservation before touching Docker. Tag the frozen image
        # ID, since another release can already have replaced latest.
        docker('image', 'tag', cache['protected'][WEB_BUILD_TAG]['id'], pin, cwd=cwd)
        if image_identity(cwd, pin) != cache['protected'][WEB_BUILD_TAG]:
            raise ValueError('Unable to secure the recorded release Web image')


def decide_cache(path, ident, decision, evidence, build_ref=None, metadata=None):
    state = load_ownership(path)
    cache = state['buildkit']
    if metadata:
        # A long run can outlive the daemon's bounded build history. The caller
        # can supply its original buildx --metadata-file from the attempt.
        metadata = metadata.resolve(strict=True)
        if not metadata.is_relative_to(path.resolve().parent):
            raise ValueError('Expected build metadata under the ownership directory')
        ref = json.loads(metadata.read_bytes())['buildx.build.ref']
        if not ref.startswith(cache['builder'] + '/') or build_ref and build_ref != ref:
            raise ValueError('Build metadata identifies a different worker or build')
        build_ref = ref
        if ref not in cache['build_refs']:
            cache['build_refs'].append(ref)
    if (cache['mode'] != 'shared' or ident not in cache.get('records', {}) or not evidence.strip()
            or decision not in ('remove', 'retain', 'foreign')
            or decision == 'remove' and build_ref not in cache['build_refs']):
        raise ValueError('Review an observed cache ID with ownership evidence or a named consumer')
    cache['records'][ident].update(decision=decision, evidence=evidence, build_ref=build_ref)
    write(path, state)


def reviewed_cache(state):
    cache = state.get('buildkit')
    if not cache:
        return
    if cache['mode'] == 'private':
        if (not re.fullmatch(r'zenptt-cache-[0-9a-f]{32}', cache['builder'])
                or not re.fullmatch(r'zenptt-node-[0-9a-f]{32}', cache['node'])):
            raise ValueError('Invalid private builder identity')
    elif cache['mode'] == 'shared':
        if 'records' not in cache:
            raise ValueError('Seal the shared builder observation before cleanup')
        for ident, record in cache['records'].items():
            if (not re.fullmatch('[a-z0-9]{25}', ident) or ident in cache['baseline']
                    or record['decision'] not in ('remove', 'retain', 'foreign') or not record.get('evidence')
                    or record['decision'] == 'remove' and record.get('build_ref') not in cache['build_refs']):
                raise ValueError(f'Unresolved or invalid BuildKit cache record: {ident}')
    else:
        raise ValueError('Unknown BuildKit ownership mode')


def cache_leaves(cache, live):
    targets = {i for i, r in cache['records'].items() if r['decision'] == 'remove'}
    remaining = targets.intersection(live)
    if not remaining:
        return set()
    parents = {p for r in live.values() for p in (r['Parents'] or [])}
    external = {p for i, r in live.items() if i not in targets for p in (r['Parents'] or [])}
    for i in remaining:
        if not live[i]['Reclaimable'] or live[i]['CreatedAt'] != cache['records'][i]['created'] or i in external:
            raise ValueError(f'Cache identity, lease or external dependency blocks removal: {i}')
    if not remaining - parents:
        raise ValueError('No removable cache leaf')
    return remaining - parents


def verify_cache_owner(state):
    cache = state['buildkit']
    cwd, builder = state['cwd'], cache['builder']
    if cache['mode'] == 'private':
        actual = builders(cwd).get(builder)
        if actual:
            if (actual['Driver'] != 'docker-container'
                    or [(n['Name'], n['Endpoint']) for n in actual['Nodes']] != [(cache['node'], cache['endpoint'])]):
                raise ValueError('Refusing to retire a replaced builder')
        elif private_resources(cwd, cache['node']):
            raise ValueError('Unregistered private builder still has resources')
        return actual
    check_worker(cwd, cache)
    cache_leaves(cache, cache_records(cwd, builder))


def cleanup_cache(state, successor=None):
    cache = state['buildkit']
    cwd, builder = state['cwd'], cache['builder']
    owner = verify_cache_owner(state)
    if cache['mode'] == 'private':
        if owner:
            docker('buildx', 'rm', builder, cwd=cwd)
        if builder in builders(cwd) or private_resources(cwd, cache['node']):
            raise ValueError('Private builder or its cache storage still exists')
        outcome = {'builder_removed': True}
    else:
        while True:
            live = cache_records(cwd, builder)
            leaves = cache_leaves(cache, live)
            if not leaves:
                break
            ident = min(leaves)
            selector = ('--filter', 'id=' + ident)
            selected = cache_records(cwd, builder, *selector)
            if set(selected) != {ident}:
                raise ValueError('Cache filter must select exactly the reviewed record')
            docker('buildx', 'prune', '--builder', builder, '--all', '--force', *selector, cwd=cwd)
            if cache_records(cwd, builder, *selector):
                raise ValueError(f'Cache retirement incomplete: {ident}')
        outcome = {'verified_absent': sorted(cache['records'].keys() - live.keys()),
                   'still_present': sorted(cache['records'].keys() & live.keys())}
    proof = check_protected(state, successor=successor)
    if proof:
        outcome['web_pin'] = proof
    return outcome


def check_protected(state, *, successor=None):
    cache = state['buildkit']
    pin = release_web_pin(state)
    if 'web_pin' in cache and (not pin or cache['web_pin'] != pin):
        raise ValueError('Unexpected release protection tag')
    proof = None
    for tag, expected in cache['protected'].items():
        actual = image_identity(state['cwd'], tag)
        if tag == WEB_BUILD_TAG and pin and successor is not None:
            # The caller binds the later accepted attempt using the release's
            # ordered registry and reviewed hashes. Do not infer this from tags.
            other = successor.get('buildkit', {})
            if (not release_web_pin(successor) or successor['job'] == state['job']
                    or successor['cwd'] != state['cwd'] or successor['engine'] != state['engine']
                    or other['builder'] != cache['builder'] or other['worker'] != cache['worker']
                    or other['protected'][tag] != actual):
                raise ValueError(f'Protected image ID or layers changed: {tag}')
        elif actual != expected:
            raise ValueError(f'Protected image ID or layers changed: {tag}')
        if tag == WEB_BUILD_TAG and (actual != expected or 'web_pin' in cache):
            if image_identity(state['cwd'], pin) != expected:
                raise ValueError(f'Protected original image ID or layers changed: {pin}')
            proof = {'tag': pin, 'original': expected, 'latest': actual}
    return proof


def retire_web_pin(state, proof):
    """Release a temporary pin only after its successful post-cleanup proof is journaled."""
    cwd = state['cwd']
    tag = release_web_pin(state)
    if (not tag or proof['tag'] != tag or proof['original'] != state['buildkit']['protected'][WEB_BUILD_TAG]
            or docker('info', '--format', '{{.ID}}', cwd=cwd).stdout.strip() != state['engine']
            or image_identity(cwd, WEB_BUILD_TAG) != proof['latest']):
        raise ValueError('Release image protection receipt or current owner differs')
    if tag in tagged_images(cwd):
        if image_identity(cwd, tag) != proof['original']:
            raise ValueError(f'Refusing to remove a changed protection tag: {tag}')
        docker('image', 'rm', '--no-prune', tag, cwd=cwd)
    if tag in tagged_images(cwd) or image_identity(cwd, WEB_BUILD_TAG) != proof['latest']:
        raise ValueError('Release image protection handoff did not finish')


def cleanup(path, *, keep_record=False, successor=None):
    """Check current ownership on each attempt. Docker removal never uses force on images."""
    state = load_ownership(path)
    cwd = state['cwd']
    project = state.get('project')
    job = project or state['job']
    if 'buildkit' in state:
        reviewed_cache(state)
        if check_protected(state, successor=successor) and not keep_record:
            raise ValueError('Release image protection requires the delivery closure receipt')
        verify_cache_owner(state)
    if 'images' in state:
        current = tagged_images(cwd)
        if any(tag in current and current[tag] != image for tag, image in state['images'].items()):
            raise ValueError('An owned Docker tag now refers to a different image')
    label = ('--filter', f'label=com.docker.compose.project={project}' if project
             else f'label=org.zenptt.test.run={job}')
    errors = []

    def attempt(action):
        try:
            return action()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            errors.append(str(error) + ('\n' + error.stderr if getattr(error, 'stderr', None) else ''))
            return None

    kinds = [('container', ('-fv',))]
    if project:
        kinds.extend([('network', ()), ('volume', ())])
    for kind, options in kinds:
        def objects():
            owned = ids(kind, cwd, *label)
            if kind == 'volume':
                return owned.intersection(state['names']['volume'])
            return owned

        targets = sorted(attempt(objects) or ())
        if kind == 'container':
            # Service observers finish and seal evidence on ordinary shutdown.
            for item in targets:
                attempt(lambda: docker(kind, 'stop', '--time', '5', item, cwd=cwd))
        for item in targets:
            attempt(lambda: docker(kind, 'rm', *options, item, cwd=cwd))
        remaining = attempt(objects)
        if remaining:
            errors.append(f'Remaining {kind} resources for {job}: {sorted(remaining)}')
    current = attempt(lambda: tagged_images(cwd))
    for tag in sorted(set(state['tags']).intersection(current or ())):
        if 'images' in state and current[tag] != state['images'][tag]:
            raise ValueError(f'Owned Docker image changed: {tag}')
        attempt(lambda: docker('image', 'rm', '--no-prune', tag, cwd=cwd))
    current = attempt(lambda: tagged_images(cwd))
    remaining = set(state['tags']).intersection(current or ())
    if remaining:
        errors.append(f'Remaining image tags for {job}: {sorted(remaining)}')
    if errors:
        raise RuntimeError('\n'.join(errors))
    outcome = cleanup_cache(state, successor) if 'buildkit' in state else None
    if not keep_record:
        path.unlink(missing_ok=True)
    return outcome


def recover(path):
    """Collect interrupted child diagnostics before releasing its recorded resources."""
    state = load_ownership(path)
    cwd = state['cwd']
    project = state.get('project')
    job = project or state['job']
    label = ('--filter', f'label=com.docker.compose.project={project}' if project
             else f'label=org.zenptt.test.run={job}')
    result_path = path.with_name('result.json')
    result = json.loads(result_path.read_bytes()) if result_path.exists() else {}
    result.setdefault('primary_error', 'Test runner was interrupted before finalization')
    if not result['primary_error']:
        result['primary_error'] = 'Test runner did not complete resource cleanup'
    collection = result.setdefault('collection_errors', [])
    failures = []
    previous_errors = result.get('cleanup_errors', [])
    if previous_errors:
        result.setdefault('previous_cleanup_errors', []).extend(previous_errors)
    result['cleanup_errors'] = failures
    try:
        log = path.with_name('interrupted-services.log')
        with log.open('a', encoding='utf-8') as stream:
            for container in sorted(ids('container', cwd, *label)):
                try:
                    output = docker('container', 'logs', '--timestamps', container, cwd=cwd)
                    stream.write(f'{container}\n{output.stdout}{output.stderr}')
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    collection.append(str(error))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        collection.append(str(error))
    for relative in ('audio-probe/audio-render-probe.js', 'www/test-audio/audio-render-probe.js'):
        source = path.parent / relative
        try:
            if source.parent.resolve().is_relative_to(path.parent.resolve()):
                source.unlink(missing_ok=True)
        except OSError as error:
            failures.append(str(error))
    try:
        cleanup(path)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        failures.append(str(error))
    result.update(run_id=result.get('run_id', job), status='failed', finished_at=now(),
                  cleanup_status='failed' if path.exists() or failures else 'complete')
    write(result_path, result)
    return result


def command(kind, arguments, *, attempt=None):
    """Run a selected direct check with isolated framework output."""
    root = Path(__file__).resolve().parents[1]
    cwd = Path.cwd()
    run_id = uuid.uuid4().hex
    if attempt is not None:
        run_id = f'{attempt}-{run_id}'
    directory = root / 'acceptance/artifacts/direct-tests' / run_id
    if attempt is None:
        directory.mkdir(parents=True)
    else:
        closure = runpy.run_path(str(Path(__file__).with_name('close-acceptance.py')))
        closure['reserve_direct_run'](root, attempt, directory)
    result = dict(run_id=run_id, started_at=now(), status='failed',
                  primary_error=None, cleanup_errors=[], checks=[])
    env = os.environ.copy()
    env['ZENPTT_TEST_RUN_DIRECTORY'] = str(directory)
    try:
        build = runpy.run_path(str(root / 'scripts/build-inputs.py'))
        result['build_id'] = hashlib.sha256(build['canonical'](build['source_files'](root))).hexdigest()
        if kind == 'pytest':
            env.update(COVERAGE_FILE=str(directory / '.coverage'), PYTHONDONTWRITEBYTECODE='1')
            env['PYTHONPATH'] = str(root / 'headless/src') + os.pathsep + str(root / 'server') + (
                os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
            arguments = [sys.executable, '-m', 'pytest', '-p', 'no:cacheprovider',
                         '--basetemp', str(directory / 'pytest'), *arguments]
        elif kind == 'gradle':
            cwd = root / 'android'
            launcher = cwd / ('gradlew.bat' if os.name == 'nt' else 'gradlew')
            arguments = [str(launcher), '-I', str(root / 'scripts/test-local-jvm.gradle'),
                         f'-Dzenptt.buildRoot={directory / "build"}', *arguments]
        elif kind == 'npm':
            cwd = root / 'web'
            env['ZENPTT_PLAYWRIGHT_OUTPUT'] = str(directory / 'playwright')
            npm = shutil.which('npm')
            if not npm:
                raise FileNotFoundError('npm is unavailable')
            arguments = [npm, *arguments]
        else:
            pwsh = shutil.which('pwsh')
            if not pwsh:
                raise FileNotFoundError('PowerShell 7 is unavailable')
            arguments = [pwsh, '-NoProfile', '-File', *arguments]
        with (directory / 'command.log').open('xb') as log:
            process = subprocess.run([sys.executable, root / 'scripts/run-bounded.py', '1200', *arguments],
                                     cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT)
        if process.returncode:
            raise RuntimeError(f'{kind} exited with code {process.returncode}')
        result['checks'] = arguments
        result['status'] = 'passed'
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        result['primary_error'] = str(error) or type(error).__name__
    finally:
        cleanup_status = 'pending'
        if result['status'] == 'passed':
            try:
                prune(directory)
                cleanup_status = 'complete'
            except (OSError, ValueError) as error:
                result['cleanup_errors'].append(str(error))
                result['status'] = 'failed'
                cleanup_status = 'failed'
        result['cleanup_status'] = cleanup_status
        if (directory / 'command.log').is_file():
            result['log'] = 'command.log'
        result['finished_at'] = now()
        write(directory / 'result.json', result)
        print(f'{kind} {result["status"]}. Result: {directory / "result.json"}')
    return int(result['status'] != 'passed')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='operation', required=True)
    start = commands.add_parser('prepare')
    start.add_argument('path', type=Path)
    start.add_argument('project')
    start.add_argument('compose', nargs=argparse.REMAINDER)
    named = commands.add_parser('prepare-named')
    named.add_argument('path', type=Path)
    named.add_argument('job')
    named.add_argument('tags', nargs='*')
    direct = commands.add_parser('command')
    direct.add_argument('--attempt', help='Register this run with an open release attempt')
    direct.add_argument('kind', choices=('pytest', 'gradle', 'npm', 'pwsh'))
    direct.add_argument('arguments', nargs=argparse.REMAINDER)
    for operation in ('cleanup', 'prune', 'recover', 'bind-images'):
        commands.add_parser(operation).add_argument('path', type=Path)
    for operation in ('private-builder', 'shared-builder', 'seal-cache', 'select-builder'):
        start_cache_parser = commands.add_parser(operation)
        start_cache_parser.add_argument('path', type=Path)
        if operation == 'select-builder':
            start_cache_parser.add_argument('--compose', action='store_true')
        else:
            start_cache_parser.add_argument('--protect', action='append', default=[])
    decision = commands.add_parser('decide-cache')
    decision.add_argument('path', type=Path)
    decision.add_argument('cache_id')
    decision.add_argument('decision', choices=('remove', 'retain', 'foreign'))
    decision.add_argument('evidence')
    decision.add_argument('--build-ref')
    decision.add_argument('--metadata-file', type=Path)
    args = parser.parse_args()
    if args.operation != 'command':
        artifacts = (Path(__file__).resolve().parents[1] / 'acceptance/artifacts').resolve()
        target = args.path.resolve()
        if target == artifacts or not target.is_relative_to(artifacts):
            raise ValueError(f'Test resource record is outside the run artifacts: {args.path}')
        if args.operation != 'prune' and target.name != 'docker-ownership.json':
            raise ValueError(f'Unexpected Docker ownership record: {args.path}')
    if args.operation == 'prepare':
        prepare(args.path, Path.cwd(), args.project, args.compose)
    elif args.operation == 'prepare-named':
        prepare_named(args.path, Path.cwd(), args.job, args.tags)
    elif args.operation == 'bind-images':
        bind_images(args.path)
    elif args.operation == 'select-builder':
        print(select_builder(args.path, compose=args.compose))
    elif args.operation in ('private-builder', 'shared-builder'):
        print(start_cache(args.path, shared=args.operation == 'shared-builder', protect=args.protect))
    elif args.operation == 'seal-cache':
        seal_cache(args.path, args.protect)
    elif args.operation == 'decide-cache':
        decide_cache(args.path, args.cache_id, args.decision, args.evidence, args.build_ref, args.metadata_file)
    elif args.operation == 'cleanup':
        if args.path.exists():
            cleanup(args.path)
    elif args.operation == 'recover':
        if args.path.exists() and recover(args.path)['cleanup_status'] != 'complete':
            raise RuntimeError('Test run still has cleanup errors')
    elif args.operation == 'command':
        arguments = args.arguments[1:] if args.arguments[:1] == ['--'] else args.arguments
        sys.exit(command(args.kind, arguments, attempt=args.attempt))
    else:
        prune(args.path)


if __name__ == '__main__':
    try:
        main()
    except (OSError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        if getattr(error, 'stderr', None):
            print(error.stderr, file=sys.stderr)
        sys.exit(1)
