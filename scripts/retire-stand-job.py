"""Retire one verified stand staging directory. Invoked over pinned SSH by version closure."""

import base64
import fcntl
import hashlib
import json
from pathlib import Path
import re
import stat
import subprocess
import sys
import time


INSTALL = Path('/opt/zenptt')
FILES = {'install-update.sh', 'server.env', 'zenptt.apk', 'zenptt-server.zip'}
STAGED = FILES | {'install-stand-delivery.py', 'SHA256SUMS', 'installer.log', 'result.json', 'cleanup.json'}


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def unit_state(unit):
    result = subprocess.run(['systemctl', 'show', unit, '-p', 'LoadState', '-p', 'ActiveState',
                             '-p', 'SubState', '-p', 'Result', '-p', 'ExecStopPost'],
                            capture_output=True, text=True, timeout=15)
    fields = dict(line.split('=', 1) for line in result.stdout.splitlines())
    if result.returncode and not (result.returncode == 4 and fields.get('LoadState') == 'not-found'):
        raise ValueError(f'Cannot inspect {unit}: {result.stderr}')
    return fields


def live_services():
    ids = subprocess.check_output(['docker', 'ps', '-aq', '--filter', 'label=com.docker.compose.project=zenptt'],
                                  text=True, timeout=15).split()
    if len(ids) != 3:
        raise ValueError('Unexpected running service count')
    inspected = json.loads(subprocess.check_output(['docker', 'inspect', *ids], timeout=15))
    result = {}
    for service in inspected:
        state = service['State']
        if not state['Running'] or state['Restarting'] or state.get('Health', {}).get('Status', 'healthy') != 'healthy':
            raise ValueError('Stand service is not ready')
        result[service['Config']['Labels']['com.docker.compose.service']] = service['Id']
    if set(result) != {'caddy', 'zenptt-server', 'echo-supervisor'}:
        raise ValueError('Stand service identity differs')
    names = ('zenptt_caddy-data', 'zenptt_caddy-config', 'zenptt_diagnostics-data')
    volumes = json.loads(subprocess.check_output(['docker', 'volume', 'inspect', *names], timeout=15))
    return {'containers': result, 'volumes': {v['Name']: [v['Driver'], v['Mountpoint'], v['CreatedAt']] for v in volumes}}


def retire(request, install=INSTALL):
    job = request['run_id']
    if not re.fullmatch(r'[0-9]{14}-[a-f0-9]{12}', job):
        raise ValueError('Invalid stand job ID')
    folder = install / '.deliveries' / job
    unit = 'zenptt-release-' + job + '.service'
    files = request['installed']['files']
    proof = request.get('prepared')
    if (folder.resolve() != folder or set(files) != FILES or
            any(not re.fullmatch('[a-f0-9]{64}', value) for value in files.values())):
        raise ValueError('Invalid stand job or delivery inventory')
    with (install / '.install.lock').open('r') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if ((install / 'state/activation.pending').exists() or
                any(digest(install / name) != expected for name, expected in files.items())):
            raise ValueError('Pending activation or active package differs')
        state = unit_state(unit)
        services = live_services()
        if proof is not None and services != proof['services']:
            raise ValueError('Active containers changed after stand retirement preflight')
        if not folder.exists():
            if proof is None or state['LoadState'] != 'not-found':
                raise ValueError('Stand staging or unit state is ambiguous')
            return {'status': 'removed', 'services': services}
        identity = [folder.stat().st_dev, folder.stat().st_ino]
        members = {}
        for path in folder.iterdir():
            if path.name not in STAGED or not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError(f'Unexpected staging entry: {path.name}')
            members[path.name] = digest(path)
        if proof is None:
            if not STAGED - {'cleanup.json'} <= members.keys():
                raise ValueError('Incomplete staging directory')
            installed = json.loads((folder / 'result.json').read_bytes())
            if (installed != request['installed'] or installed['status'] != 'passed' or
                    members['SHA256SUMS'] != installed['input_sha256'] or
                    any(members[n] != h for n, h in files.items())):
                raise ValueError('Stand receipt differs from the accepted installation')
            manifest = {n: h for h, n in (line.split() for line in (folder / 'SHA256SUMS').read_text().splitlines())}
            if manifest != {n: members[n] for n in FILES | {'install-stand-delivery.py'}}:
                raise ValueError('Stand worker or staged files differ')
            if state['LoadState'] != 'not-found' and state['ActiveState'] != 'inactive':
                if (state['ActiveState'], state['SubState'], state['Result']) != ('active', 'exited', 'success') or (
                        f'{folder}/install-stand-delivery.py --finalize' not in state['ExecStopPost']):
                    raise ValueError('Expected the completed release unit and its own finalizer')
                subprocess.run(['systemctl', 'stop', unit], check=True, timeout=150)
            deadline = time.monotonic() + 15
            while unit_state(unit)['LoadState'] != 'not-found':
                if time.monotonic() >= deadline:
                    raise ValueError('Transient unit is still loaded')
                time.sleep(.25)
            finalizer = json.loads((folder / 'cleanup.json').read_bytes())
            if (finalizer.get('service_result') != 'success' or finalizer['cleanup_exit'] is not None
                    or 'cleanup_error' in finalizer
                    or live_services() != services):
                raise ValueError('Unit retirement or live runtime verification failed')
            members.update({n: digest(folder / n) for n in ('installer.log', 'cleanup.json')})
            return {'identity': identity, 'files': members, 'services': services, 'finalizer': finalizer}
        if (state['LoadState'] != 'not-found' or identity != proof['identity'] or set(proof['files']) != STAGED
                or any(proof['files'].get(n) != h for n, h in members.items())):
            raise ValueError('Reviewed stand directory or unit changed during retirement')
        for name in members:
            (folder / name).unlink()
        folder.rmdir()
        if folder.exists() or live_services() != services:
            raise ValueError('Stand retirement did not finish')
        return {'status': 'removed', 'services': services}


if __name__ == '__main__':
    print(json.dumps(retire(json.loads(base64.b64decode(sys.argv[1], validate=True)))))
