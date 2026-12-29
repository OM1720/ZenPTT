"""Verify Docker and file ownership on a real, isolated Compose project."""

import argparse
import json
from pathlib import Path
import runpy
import subprocess
import sys
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[2]
RUN = runpy.run_path(str(ROOT / 'scripts/test-run.py'))


def verify(image):
    unique = 'zenptt-cleanup-check-' + uuid4().hex
    directory = ROOT / 'acceptance/artifacts/lifecycle-controls' / unique
    directory.mkdir(parents=True)

    def docker(*args):
        return RUN['docker'](*args, cwd=directory).stdout.strip()

    control = directory / 'existing.txt'
    control.write_bytes(b'pre-existing control\n')
    protected = {kind: unique + '-existing-' + kind for kind in ('container', 'volume', 'network')}
    alias = unique + '-alias:latest'
    docker('image', 'inspect', image)
    created = []
    results = {}
    try:
        docker('image', 'tag', image, alias)
        created.append(('image', alias, ()))
        docker('volume', 'create', protected['volume'])
        created.append(('volume', protected['volume'], ()))
        docker('network', 'create', protected['network'])
        created.append(('network', protected['network'], ()))
        docker('run', '-d', '--name', protected['container'], '--network', protected['network'],
               '-v', protected['volume'] + ':/keep', '--entrypoint', 'sh', image,
               '-c', 'echo protected >/keep/witness && sleep 600')
        created.append(('container', protected['container'], ('-fv',)))
        identities = {kind: docker(kind, 'inspect', '--format', '{{.Id}}' if kind != 'volume' else '{{.Name}}',
                                   name) for kind, name in protected.items()}
        shared_id = docker('image', 'inspect', '--format', '{{.Id}}', image)
        assert docker('exec', protected['container'], 'cat', '/keep/witness') == 'protected'
        for mode in ('success', 'failure', 'partial', 'timeout'):
            project = unique + '-' + mode
            work = directory / mode
            work.mkdir()
            compose_path = work / 'compose.json'
            service = dict(build={'context': str(work)}, pull_policy='never', entrypoint=['sh', '-c'],
                           command=['echo run-observation; sleep 600'], volumes=['scratch:/scratch'])
            RUN['write'](compose_path, dict(services={'test': service}, volumes={'scratch': {}}))
            (work / 'Dockerfile').write_text(f'FROM {image}\n', encoding='utf-8')
            compose = ['compose', '-p', project, '-f', str(compose_path)]
            state = work / 'docker-ownership.json'
            RUN['prepare'](state, directory, project, compose)
            probe = work / 'audio-probe/audio-render-probe.js'
            probe.parent.mkdir()
            probe.write_text('// transient\n', encoding='utf-8')
            tag = project + '-test:latest'
            try:
                # Exercise exact tag removal when the image already has other owners.
                docker('image', 'tag', image, tag)
                RUN['bind_images'](state)
                assert json.loads(state.read_bytes())['images'][tag] == shared_id
                docker(*compose, 'up', '--no-build', '-d')
                if mode == 'partial':
                    try:
                        docker(*compose, 'up', '--no-build', '-d', 'missing-service')
                    except subprocess.CalledProcessError:
                        pass
                    else:
                        raise AssertionError('Expected startup error')
                if mode == 'timeout':
                    code = subprocess.run([sys.executable, ROOT / 'scripts/run-bounded.py', '1',
                                           sys.executable, '-c', 'import time; time.sleep(60)']).returncode
                    assert code == 124
                if mode == 'success':
                    assert 'run-observation' in docker(*compose, 'logs', 'test')
                    probe.unlink()
                    bound = json.loads(state.read_bytes())
                    RUN['write'](state, dict(bound, images={tag: 'sha256:' + '0' * 64}))
                    try:
                        RUN['cleanup'](state, keep_record=True)
                    except ValueError as exc:
                        assert 'different image' in str(exc)
                    else:
                        raise AssertionError('Changed image identity did not stop cleanup')
                    assert tag in RUN['tagged_images'](directory)
                    RUN['write'](state, bound)
                    RUN['cleanup'](state, keep_record=True)
                    assert state.exists() and tag not in RUN['tagged_images'](directory)
                    RUN['cleanup'](state)
                    RUN['write'](work / 'result.json', dict(status='passed', checks=['run-observation'],
                                                          run_id=project, build_id=shared_id,
                                                          finished_at=RUN['now'](), cleanup_status='complete'))
                    RUN['prune'](work)
                    assert {p.name for p in work.iterdir()} == {'result.json'}
                else:
                    RUN['write'](work / 'result.json', dict(primary_error=mode, build_id=shared_id))
                    result = RUN['recover'](state)
                    assert result['primary_error'] == mode and result['cleanup_status'] == 'complete'
                    assert 'run-observation' in (work / 'interrupted-services.log').read_text('utf-8')
                assert not probe.exists()
                label = ('--filter', f'label=com.docker.compose.project={project}')
                assert all(not RUN['ids'](kind, directory, *label)
                           for kind in ('container', 'volume', 'network'))
                assert tag not in RUN['tagged_images'](directory)
                assert control.read_bytes() == b'pre-existing control\n'
                assert docker('exec', protected['container'], 'cat', '/keep/witness') == 'protected'
                for kind, name in protected.items():
                    assert docker(kind, 'inspect', '--format', '{{.Id}}' if kind != 'volume' else '{{.Name}}',
                                  name) == identities[kind]
                assert docker('image', 'inspect', '--format', '{{.Id}}', alias) == shared_id
                results[mode] = 'passed'
            finally:
                if state.exists():
                    RUN['recover'](state)
    finally:
        for kind, item, options in reversed(created):
            docker(kind, 'rm', *options, item)
    RUN['write'](directory / 'result.json', dict(run_id=unique, build_id=shared_id,
                                               finished_at=RUN['now'](), checks=results, status='passed'))
    RUN['prune'](directory)
    print(directory / 'result.json')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('image', help='Existing local image with sh, sleep and cat')
    verify(parser.parse_args().image)
