"""Verify private builder retirement and exact-ID pruning using scratch-only inputs."""

import json
from pathlib import Path
import runpy
import subprocess
import uuid


ROOT = Path(__file__).resolve().parents[2]
RUN = runpy.run_path(str(ROOT / 'scripts/test-run.py'))


def verify():
    job = 'zenptt-cache-check-' + uuid.uuid4().hex
    work = ROOT / 'acceptance/artifacts/lifecycle-controls' / job
    work.mkdir(parents=True)
    owner = work / 'docker-ownership.json'
    shared = work / 'shared/docker-ownership.json'
    shared.parent.mkdir()
    tag = 'zenptt-web-build:latest'
    before = RUN['image_identity'](ROOT, tag)
    native = RUN['docker']('context', 'show', cwd=ROOT).stdout.strip()
    native_records = RUN['cache_records'](ROOT, native)
    witness = next((i for i, r in native_records.items() if r['Shared']), None)
    output_tag = job + ':latest'
    RUN['prepare_named'](owner, ROOT, job, [output_tag])

    def build(version):
        context = work / 'input'
        context.mkdir(exist_ok=True)
        name = f'{job}-{version}'
        (context / name).write_text(name)
        (context / 'Dockerfile').write_text(f'FROM scratch\nCOPY {name} /{name}\n')
        if version == 'control':
            compose = work / 'compose.json'
            RUN['write'](compose, {'services': {'control': {'build': str(context), 'image': output_tag}}})
            subprocess.run(['docker', 'compose', '-p', job, '-f', compose, 'build', '--builder', builder],
                           check=True, timeout=180)
            RUN['bind_images'](owner)
            return
        metadata = work / (version + '.json')
        subprocess.run(['docker', 'buildx', 'build', '--builder', builder, '--output=type=cacheonly',
                        '--metadata-file', metadata, context], check=True, timeout=180)
        return json.loads(metadata.read_bytes())['buildx.build.ref']

    try:
        builder = RUN['start_cache'](owner, protect=[tag])
        build('control')
        RUN['prepare_named'](shared, ROOT, job + '-shared', [])
        RUN['start_cache'](shared, shared=True, shared_builder=builder, protect=[tag])
        control = set(RUN['cache_records'](ROOT, builder))
        assert control
        ref = build('changed')
        RUN['seal_cache'](shared)
        state = RUN['load_ownership'](shared)
        candidates = set(state['buildkit']['records'])
        assert candidates and candidates.isdisjoint(control) and ref in state['buildkit']['build_refs']
        try:
            RUN['cleanup'](shared)
        except ValueError as exc:
            assert 'Unresolved' in str(exc)
        else:
            raise AssertionError('Unreviewed cache removal succeeded')
        rows = RUN['cache_records'](ROOT, builder)
        assert candidates <= rows.keys()
        # This worker was created exclusively for this fixture. Classify just the
        # COPY carrying our unique input; other cache records are control witnesses.
        owned = {i for i in candidates if job + '-changed' in rows[i]['Description']}
        assert owned
        for i in candidates:
            RUN['decide_cache'](shared, i, 'remove' if i in owned else 'retain',
                                'Unique fixture COPY' if i in owned else 'Shared cleanup control witness', ref)
        for _ in range(2):
            outcome = RUN['cleanup'](shared, keep_record=True)
            assert set(outcome['verified_absent']) == owned
            remaining = set(RUN['cache_records'](ROOT, builder))
            assert remaining == set(rows) - owned
            assert RUN['image_identity'](ROOT, tag) == before
        RUN['cleanup'](shared)
        RUN['cleanup'](owner, keep_record=True)
        RUN['cleanup'](owner)
        assert builder not in RUN['builders'](ROOT)
        observation = work / 'native/docker-ownership.json'
        observation.parent.mkdir()
        RUN['prepare_named'](observation, ROOT, job + '-native', [])
        assert RUN['start_cache'](observation, shared=True, protect=[tag]) == native
        RUN['seal_cache'](observation)
        for i in RUN['load_ownership'](observation)['buildkit']['records']:
            RUN['decide_cache'](observation, i, 'foreign', 'This control issued no builds on the native worker')
        RUN['cleanup'](observation)
        if witness:
            assert RUN['cache_records'](ROOT, native)[witness]['CreatedAt'] == native_records[witness]['CreatedAt']
        assert RUN['image_identity'](ROOT, tag) == before
        RUN['write'](work / 'result.json', dict(status='passed', run_id=job, builder=builder,
                    removed_ids=sorted(owned), preserved_control_ids=sorted(control), native_witness=witness,
                    protected=before, build_ref=ref))
    finally:
        if owner.exists():
            RUN['cleanup'](owner)
    RUN['prune'](work)
    print(work / 'result.json')


if __name__ == '__main__':
    verify()
