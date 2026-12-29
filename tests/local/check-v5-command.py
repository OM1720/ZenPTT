"""Capture named local native codec and process checks."""

import asyncio
import functools
import hashlib
import inspect
import json
import os
from pathlib import Path
import runpy
import sys


def native(script):
    namespace = runpy.run_path(script, run_name='v5_observed_script')
    globals_ = namespace['main'].__globals__
    returned = set()
    basename = Path(script).name
    source = 'test-headless-audio.py' if basename == 'test-audio.py' else 'test-headless-signal.py'
    for name, function in list(globals_.items()):
        if not name.startswith('verify_') or not inspect.isfunction(function):
            continue
        node = 'scripts/' + source + '::' + name
        if inspect.iscoroutinefunction(function):
            @functools.wraps(function)
            async def observed_async(*args, _function=function, _node=node, **kwargs):
                value = await _function(*args, **kwargs)
                returned.add(_node)
                return value
            globals_[name] = observed_async
        else:
            @functools.wraps(function)
            def observed(*args, _function=function, _node=node, **kwargs):
                value = _function(*args, **kwargs)
                returned.add(_node)
                return value
            globals_[name] = observed
    sys.argv = [script]
    result = globals_['main']()
    if inspect.isawaitable(result):
        asyncio.run(result)
    directory = os.environ.get('ZENPTT_V5_NATIVE_DIRECTORY')
    originals = {}
    if directory:
        base = Path(directory)
        for path in sorted(base.rglob('*')):
            if path.is_symlink():
                raise ValueError('Native original is a symlink')
            if path.is_file():
                originals[path.relative_to(base).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    # Emit only after the entire original script has completed, including its
    # expected-exception negative controls. A returned helper alone is no verdict.
    print('V5_NATIVE_RESULT ' + json.dumps({'media_protocol': 'zenptt.v5',
          'complete': True, 'returned_nodes': sorted(returned), 'originals': originals}), flush=True)


if __name__ == '__main__':
    if len(sys.argv) != 3 or sys.argv[1] != 'native':
        raise SystemExit('Usage: check-v5-command.py native SCRIPT')
    native(sys.argv[2])
