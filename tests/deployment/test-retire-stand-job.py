"""Exercise remote release retirement in an empty Ubuntu systemd/Docker fixture."""

import base64
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
from uuid import uuid4


def main(scripts, image):
    root = Path('/opt/zenptt')
    if Path('/proc/1/comm').read_text().strip() != 'systemd' or root.exists():
        raise ValueError('Use an empty disposable systemd host')
    docker = ['docker', '--host', 'unix:///var/run/docker.sock']
    if subprocess.check_output([*docker, 'ps', '-aq']).strip() or subprocess.check_output([*docker, 'volume', 'ls', '-q']).strip():
        raise ValueError('Expected an empty private Docker daemon')
    run_id = '20260101010101-' + uuid4().hex[:12]
    job = root / '.deliveries' / run_id
    job.mkdir(parents=True)
    (root / '.install.lock').touch()
    files = {}
    for name in ('install-update.sh', 'server.env', 'zenptt.apk', 'zenptt-server.zip'):
        (root / name).write_bytes(name.encode())
        shutil.copyfile(root / name, job / name)
        files[name] = hashlib.sha256(name.encode()).hexdigest()
    worker = job / 'install-stand-delivery.py'
    shutil.copyfile(scripts / worker.name, worker)
    inventory = {**files, worker.name: hashlib.sha256(worker.read_bytes()).hexdigest()}
    sums = job / 'SHA256SUMS'
    sums.write_text(''.join(f'{h}  {n}\n' for n, h in inventory.items()))
    installed = dict(files=files, status='passed', input_sha256=hashlib.sha256(sums.read_bytes()).hexdigest())
    (job / 'result.json').write_text(json.dumps(installed))
    (job / 'installer.log').write_text('Successful fixture job\n')
    for service, volume in (('caddy', 'zenptt_caddy-data'), ('zenptt-server', 'zenptt_diagnostics-data'),
                            ('echo-supervisor', 'zenptt_caddy-config')):
        subprocess.run([*docker, 'run', '-d', '--name', service, '--network=none',
                        '--label', 'com.docker.compose.project=zenptt',
                        '--label', 'com.docker.compose.service=' + service,
                        '-v', volume + ':/control', '--entrypoint', 'sleep', image, '600'], check=True, timeout=30)
    subprocess.run([*docker, 'exec', 'caddy', 'touch', '/control/witness'], check=True, timeout=10)
    unit = 'zenptt-release-' + run_id
    subprocess.run(['systemd-run', '--unit=' + unit, '--property=RemainAfterExit=yes',
                    f'--property=ExecStopPost=/usr/bin/python3 -B {worker} --finalize', '/bin/true'],
                   check=True, timeout=20)
    for _ in range(50):
        if subprocess.check_output(['systemctl', 'show', '-p', 'SubState', '--value', unit]).strip() == b'exited':
            break
        time.sleep(.1)

    def invoke(request, *, success=True):
        data = base64.b64encode(json.dumps(request).encode()).decode()
        result = subprocess.run([sys.executable, '-B', '-', data], input=(scripts / 'retire-stand-job.py').read_bytes(),
                                capture_output=True, timeout=200)
        if success:
            if result.returncode:
                raise RuntimeError(result.stderr.decode(errors='replace'))
            return json.loads(result.stdout)
        assert result.returncode, 'Unexpected retirement success for invalid input'

    request = dict(run_id=run_id, installed=installed)
    foreign = job / 'unreviewed'
    foreign.touch()
    invoke(request, success=False)
    assert foreign.exists() and not (job / 'cleanup.json').exists()
    foreign.unlink()
    prepared = invoke(request)
    assert prepared == invoke(request)  # Lost response after the real finalizer completed.
    request['prepared'] = prepared
    (job / 'server.env').write_bytes(b'changed')
    invoke(request, success=False)
    shutil.copyfile(root / 'server.env', job / 'server.env')
    (job / 'zenptt.apk').unlink()  # Interrupted after the first verified unlink.
    assert invoke(request)['status'] == invoke(request)['status'] == 'removed'
    assert not job.exists()
    subprocess.run([*docker, 'exec', 'caddy', 'test', '-f', '/control/witness'], check=True, timeout=10)
    print('Real finalizer, interrupted staging retirement and three live services verified.')


if __name__ == '__main__':
    main(Path(sys.argv[1]), sys.argv[2])
