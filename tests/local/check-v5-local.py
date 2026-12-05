"""Bind machine reports exported by the single public local web build."""
import argparse
import json
from pathlib import Path
import runpy
import shutil


def bind(root, run):
    evidence = runpy.run_path(str(Path(__file__).with_name('check-v5-evidence.py')))
    public = runpy.run_path(str(root / 'scripts/build-inputs.py'))
    initial = evidence['read_json'](run / 'web-build/inputs.json')
    public['verify_local'](root, run / 'web-build', 'web-build', initial['source_sha256'])
    digest, required = evidence['inventory'](root, initial, 'web')
    reports = run / 'v5-web-cases'
    files = [reports / name for name in ('v5-unit.json', 'v5-codec.json')]
    expected = {node for node in required if not any('/' + part + '/' in node
                for part in ('browser', 'restart'))}
    evidence['merge']([evidence['vitest'](path, expected) for path in files], expected)
    # Keep original build receipts, without reconstructing provenance around old
    # report bytes. The public verifier above checks the actual local execution.
    for name in ('inputs.json', 'result.json', 'check.log'):
        target = reports / ('build-' + name)
        if target.exists():
            raise ValueError('Local build receipt already retained')
        shutil.copyfile(run / 'web-build' / name, target)
    value = {'media_protocol': 'zenptt.v5', 'source_sha256': initial['source_sha256'],
             'discovery_sha256': digest, 'execution_complete': True,
             'cleanup_status': 'complete',
             'reports': {path.relative_to(root).as_posix(): evidence['sha'](path) for path in files},
             'proof': {path.name: evidence['sha'](path) for path in reports.iterdir() if path.is_file()}}
    with (reports / 'receipt.json').open('x', encoding='utf-8') as stream:
        json.dump(value, stream, indent=2)
        stream.write('\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    for name in ('root', 'run'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    bind(args.root.resolve(), args.run.resolve())
