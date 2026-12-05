"""Own local test child processes and their readiness files."""

import asyncio
from contextlib import contextmanager
import json
import subprocess


@contextmanager
def child(command, log, **kwargs):
    with log.open('xb') as stream:
        process = subprocess.Popen(command, stdout=stream, stderr=subprocess.STDOUT, **kwargs)
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(3)

async def ready(path, process, seconds):
    async with asyncio.timeout(seconds):
        while not path.exists():
            if process is not None and process.poll() is not None:
                raise RuntimeError(f'{path.name} missing after process exit {process.returncode}')
            await asyncio.sleep(.02)
    return json.loads(path.read_bytes())
