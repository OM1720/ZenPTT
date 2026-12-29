"""The two headless gates share one disposable, verified Caddy TLS fixture."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import time
import uuid

HOST = 'headless.test'
URL = 'wss://' + HOST + '/ws'
CONFIG = '/etc/caddy/headless-test.Caddyfile'
ROOT_CERT = '/data/caddy/pki/authorities/local/root.crt'
ACCESS_LOG = b'\tlog {\n\t\toutput stdout\n\t\tformat json\n\t}\n'


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def test_config(raw):
    site = b'{$ZENPTT_DOMAIN} {'
    prefix, _, _ = raw.partition(site)
    if (raw.count(site) != 1
            or (prefix and not (prefix.startswith(b'{\n') and prefix.endswith(b'}\n\n')))
            or any(value in raw for value in (b'local_certs', b'skip_install_trust'))
            or any(value in raw for value in (b'v5_final_write', b'v5_dispatch'))
            or raw.count(ACCESS_LOG) != 1):
        raise ValueError('Unexpected base Caddyfile for headless TLS fixture')
    options = b'\tlocal_certs\n\tskip_install_trust\n'
    if prefix:
        return raw[:2] + options + raw[2:]
    return b'{\n' + options + b'}\n\n' + raw


def prepare(repo, base, project):
    if (not re.fullmatch('[a-z0-9][a-z0-9_-]{0,100}', project)
            or any(p.is_symlink() for p in (base, *base.parents))):
        raise ValueError('Invalid owned TLS fixture project/root')
    base.mkdir(parents=True, exist_ok=True)
    directory = base / uuid.uuid4().hex
    directory.mkdir(mode=0o755)
    observations = directory / 'observations'
    observations.mkdir()
    observations.chmod(0o777)  # Only synthetic public probe output; trust mounts stay read-only.
    original = (repo / 'Caddyfile').read_bytes().replace(b'\r\n', b'\n')
    # Preserve actual base bytes, including its line endings, in the derived file.
    raw = (repo / 'Caddyfile').read_bytes()
    derived = test_config(original)
    if b'\r\n' in raw:
        derived = derived.replace(b'\n', b'\r\n')
    (directory / 'Caddyfile').write_bytes(derived)
    certificate = dict(type='bind', source=str(directory / 'root.crt'),
                       target='/tls/root.crt', read_only=True, bind=dict(create_host_path=False))
    services = dict(caddy=dict(environment=dict(ZENPTT_DOMAIN=HOST),
        networks=dict(default=dict(aliases=[HOST])),
        command=['caddy', 'run', '--config', CONFIG, '--adapter', 'caddyfile'],
        healthcheck=dict(test=['CMD-SHELL', 'test -s ' + ROOT_CERT], interval='1s', timeout='1s', retries=60),
        volumes=[dict(type='bind', source=str(directory / 'Caddyfile'), target=CONFIG, read_only=True)]))
    for name in ('qrz-bot', 'fault-proxy'):
        services[name] = dict(environment=dict(SSL_CERT_FILE='/tls/root.crt', ZENPTT_LIVE_WS_URL=URL),
                              volumes=[certificate])
    services['qrz-bot']['volumes'] += [
        dict(type='bind', source=str(repo / 'scripts/headless-live-tls.py'), target='/tls.py', read_only=True),
        dict(type='bind', source=str(observations), target='/tls-output')]
    image = re.search(r'^    image: (caddy:[^\s]+@sha256:[a-f0-9]{64})$',
                      (repo / 'compose.yaml').read_text(), re.MULTILINE)
    if image is None:
        raise ValueError('Pinned standard Caddy image required')
    identity = dict(project=project, endpoint=URL, image_ref=image[1], original_config_sha256=sha(raw),
                    config_sha256=sha(derived))
    for name, value in (('identity.json', identity), ('compose.json', dict(services=services))):
        with (directory / name).open('x', encoding='utf-8') as stream:
            json.dump(value, stream, sort_keys=True)
    return directory


def export_root(directory, container, deadline, execute=subprocess.run, clock=time.time):
    if (any(p.is_symlink() for p in (directory, *directory.parents))
            or not re.fullmatch('[a-f0-9]{64}', container)):
        raise ValueError('Invalid TLS fixture/container identity')
    identity = json.loads((directory / 'identity.json').read_bytes())

    def command(args):
        remaining = deadline - clock()
        if remaining <= 0:
            raise TimeoutError('Original TLS startup deadline exhausted')
        result = execute(['docker', *args], capture_output=True, check=True, timeout=min(10, remaining))
        if clock() > deadline or len(result.stdout) > 1024 * 1024:
            raise ValueError('TLS fixture command exceeded startup/output bound')
        return result.stdout

    info = json.loads(command(['inspect', '--format', '{{json .}}', container]))
    labels = info['Config']['Labels']
    config_path = directory / 'Caddyfile'
    config_sources = {str(config_path)}
    if re.fullmatch('[a-zA-Z]:', config_path.drive):
        config_sources.add('/run/desktop/mnt/host/' + config_path.drive[0].lower()
                           + config_path.as_posix()[2:])
    if (labels.get('com.docker.compose.project') != identity['project']
            or labels.get('com.docker.compose.service') != 'caddy' or not info['State']['Running']
            or info['Config'].get('Image') != identity['image_ref']
            or any(info['HostConfig'].get('PortBindings', {}).values())
            or not any(m['Destination'] == CONFIG and m['Source'] in config_sources
                       and not m['RW'] for m in info['Mounts'])):
        raise ValueError('TLS Caddy ownership/configuration differs')
    raw = command(['exec', container, 'cat', CONFIG])
    if sha(raw) != identity['config_sha256']:
        raise ValueError('Actual TLS configuration differs')
    adapted = command(['exec', container, 'caddy', 'adapt', '--config', CONFIG, '--adapter', 'caddyfile'])
    config = json.loads(adapted)
    servers = config['apps']['http']['servers'].values()
    secure = [s for s in servers if ':443' in s['listen']]
    if (len(secure) != 1 or secure[0].get('listener_wrappers', []) not in
            ([], [dict(wrapper='tls')])
            or secure[0].get('logs') is None
            or b'"reverse_proxy"' not in adapted
            or any(value in adapted for value in (b'v5_final_write', b'v5_dispatch'))
            or config['apps']['pki']['certificate_authorities']['local']['install_trust'] is not False
            or not any(p.get('issuers') == [dict(module='internal')]
                       for p in config['apps']['tls']['automation']['policies'])):
        raise ValueError('Actual adapted TLS/proxy/logging/issuer policy differs')
    # Provisioning the local authority occurs before Caddy starts its listener.
    exported = command(['exec', container, 'sh', '-ec',
                        'test -f ' + ROOT_CERT + ' && test ! -L ' + ROOT_CERT
                        + ' && stat -c "%u %s" ' + ROOT_CERT + ' && cat ' + ROOT_CERT])
    metadata, pem = exported.split(b'\n', 1)
    if (metadata.split() != [b'0', str(len(pem)).encode()] or len(pem) > 65536
            or pem.count(b'-----BEGIN CERTIFICATE-----') != 1 or b'PRIVATE KEY' in pem):
        raise ValueError('Public root certificate ownership/content differs')
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=pem.decode('ascii'))
    identity.update(container_id=container, image_id=info['Image'], root_sha256=sha(pem),
                    adapted_sha256=sha(adapted))
    for name, data in (('root.crt', pem), ('adapted.json', adapted)):
        with (directory / name).open('xb') as stream:
            stream.write(data)
        (directory / name).chmod(0o644)
    # identity.json is prepared data, completed once; no old run/report is changed.
    (directory / 'identity.json').write_text(json.dumps(identity, sort_keys=True), encoding='utf-8')


async def probe(output=Path('/tls-output/probe.json'), *, timing_route=False):
    """One trust control per stack; existing live peers prove the v5 interaction."""
    context = ssl.create_default_context(cafile=os.environ['SSL_CERT_FILE'])
    if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
        raise ValueError('Verified TLS context required')
    deadline = time.monotonic() + 5
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('TLS listener startup deadline exhausted')
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(HOST, 443, ssl=context,
                                                                       server_hostname=HOST), remaining)
            break
        except ConnectionRefusedError:
            await asyncio.sleep(min(.05, remaining))
    secure = writer.get_extra_info('ssl_object')
    peer = secure.getpeercert()
    if ('DNS', HOST) not in peer['subjectAltName']:
        raise ValueError('Actual TLS peer hostname differs')
    result = dict(endpoint=URL, root_sha256=sha(Path(os.environ['SSL_CERT_FILE']).read_bytes()),
                  peer_sha256=sha(secure.getpeercert(binary_form=True)), peer=peer,
                  verify_mode=int(context.verify_mode), check_hostname=context.check_hostname,
                  uid=os.geteuid(), executable=sys.executable, cwd=os.getcwd())
    if result['uid'] != 10001 or result['cwd'] != '/app':
        raise ValueError('TLS probe must use the nonroot headless image launcher')
    writer.close()
    await writer.wait_closed()
    controls = [] if timing_route else [('untrusted', ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT), HOST),
                                         ('wrong_hostname', context, 'wrong.headless.test')]
    result['scope'] = 'timing-route' if timing_route else 'local-trust'
    for name, trust, hostname in controls:
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(HOST, 443, ssl=trust,
                                                                       server_hostname=hostname), 5)
        except ssl.SSLCertVerificationError as error:
            result[name] = dict(rejected=True, kind='certificate', code=error.verify_code)
        except ssl.SSLError as error:
            if name != 'wrong_hostname':
                raise
            result[name] = dict(rejected=True, kind='server_sni', reason=error.reason)
        else:
            writer.close()
            await writer.wait_closed()
            raise ValueError('TLS trust negative unexpectedly succeeded: ' + name)
    with output.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, sort_keys=True)
    print('headless_tls_probe ' + json.dumps(result, sort_keys=True), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    p = sub.add_parser('prepare')
    p.add_argument('base', type=Path)
    p.add_argument('project')
    p = sub.add_parser('export')
    p.add_argument('directory', type=Path)
    p.add_argument('container')
    p.add_argument('deadline', type=float)
    sub.add_parser('probe').add_argument('--timing-route', action='store_true')
    args = parser.parse_args()
    if args.action == 'prepare':
        directory = prepare(Path(__file__).resolve().parents[1], args.base.absolute(), args.project)
        print(json.dumps(dict(directory=str(directory), compose=str(directory / 'compose.json'))))
    elif args.action == 'export':
        export_root(args.directory, args.container, args.deadline)
    else:
        asyncio.run(probe(timing_route=args.timing_route))
