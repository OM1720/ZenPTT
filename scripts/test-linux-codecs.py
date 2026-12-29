"""Run the original offline codec checks and compare their Linux runtimes."""
import argparse
import ctypes
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import re
import runpy
import shutil
import subprocess
import sys
from uuid import uuid4


GROUPS = {
    'ffmpeg': ['headless/tests/test_audio.py::test_ffmpeg_decodes_stereo_mp3_to_16khz_mono',
               'headless/tests/test_audio.py::test_ffmpeg_rejects_corrupt_mp3'],
    'opus': ['scripts/test-headless-audio.py::verify_resume_decoder',
             'scripts/test-headless-audio.py::verify_qrz_oracle'],
}
PCM = ('resume', 'reset-decoder', 'new-burst', 'qrz-positive', 'qrz-gain-delay',
       'qrz-wrong-tone', 'qrz-noise', 'qrz-reordered', 'qrz-silence', 'qrz-truncated')
PROCESS_NODES = ['scripts/test-headless-signal.py::' + name for name in (
    'verify_echo_session_cleanup', 'verify_library_signal_restoration', 'verify_library_timeout',
    'verify_library_session_timeout', 'verify_harness_diagnostics')]
FILES = ['linux-ffmpeg.log', 'linux-opus.log', 'linux-ffmpeg.xml',
         'ffmpeg-identity.json', 'opus-identity.json', 'linux-process.log', 'linux-process/shutdown.jsonl',
         *(f'linux-opus/{case}/{leaf}' for case in PCM
           for leaf in ('binding.json', 'reference.pcm', 'received.pcm'))]


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def output(args):
    return subprocess.check_output(args, text=True, timeout=90).strip()


def identity(group):
    if sys.platform != 'linux' or platform.machine() != 'x86_64':
        raise ValueError('The reviewed codec runtime is Linux x86_64')
    if any(k.startswith(('LD_', 'GLIBC_TUNABLES', 'FFREPORT')) for k in os.environ):
        raise ValueError('Overridden runtime loader or decoder configuration')
    if group == 'opus':
        flags = re.findall(r'^flags\s*:\s*(.+)$', Path('/proc/cpuinfo').read_text(), re.M)
        if not flags:
            raise ValueError('Missing x86 CPU features')
        return dict(machine=platform.machine(), cpu=sorted({tuple(sorted(s.split())) for s in flags}))
    binary = Path(shutil.which('ffmpeg') or '').resolve(strict=True)
    version = output([binary, '-version'])
    libraries = {}
    for line in output(['ldd', binary]).splitlines():
        line = line.strip()
        if line.startswith('linux-vdso.so.'):
            continue
        match = re.fullmatch(r'(?:[^ ]+ => )?(/\S+) \(0x[0-9a-f]+\)', line)
        if not match:
            raise ValueError('Unresolved FFmpeg library: ' + line)
        path = Path(match[1]).resolve(strict=True)
        libraries[str(path)] = digest(path)
    avutil, = [p for p in libraries if Path(p).name.startswith('libavutil.so.')]
    return dict(machine=platform.machine(), version=version, binary=str(binary), sha256=digest(binary),
                libraries=libraries, cpu=ctypes.CDLL(avutil).av_get_cpu_flags(),
                python=sys.version, interpreter=digest(sys.executable), pytest=importlib.metadata.version('pytest'))


def docker_image(image):
    value = output(['docker', 'image', 'inspect', '--format', '{{.Id}}', image])
    if not re.fullmatch(r'sha256:[a-f0-9]{64}', value):
        raise ValueError('Docker did not resolve an immutable image')
    return value


def mount(source, target, mode='ro'):
    return ['-v', f'{source}:{target}:{mode}']


def opus_identity(image, docker_options=()):
    immutable = docker_image(image)
    info, = json.loads(output(['docker', 'image', 'inspect', immutable]))
    # The executor's Docker wrapper reserves named containers for job-owned cleanup.
    name = 'zenptt-headless-check-' + uuid4().hex + '-codec-identity'
    result = json.loads(output(['docker', 'run', '--rm', '--name', name, *docker_options, '--network=none',
                                *mount(Path(__file__).resolve(), '/codec.py'),
                                immutable, 'python', '/codec.py', 'identity', 'opus']))
    # BuildKit can attach new provenance to the exact same platform image.
    # Bind the effective container configuration and each ordered filesystem layer.
    config = json.dumps(info['Config'], sort_keys=True, separators=(',', ':')).encode()
    return dict(result, layers=info['RootFS']['Layers'], config=hashlib.sha256(config).hexdigest())


def validate(group, value):
    hex64 = r'[a-f0-9]{64}'
    if not isinstance(value, dict) or value.get('machine') != 'x86_64':
        raise ValueError('Missing Linux codec runtime identity')
    if group == 'opus':
        if (set(value) != {'machine', 'cpu', 'layers', 'config'} or not re.fullmatch(hex64, value['config'])
                or not isinstance(value['layers'], list) or not value['layers']
                or not all(re.fullmatch('sha256:' + hex64, h) for h in value['layers'])
                or not isinstance(value['cpu'], list) or not value['cpu']
                or any(not isinstance(row, list) or not row or not all(isinstance(f, str) and f for f in row)
                       for row in value['cpu'])):
            raise ValueError('Incomplete native image or CPU identity')
    elif (set(value) != {'machine', 'version', 'binary', 'sha256', 'libraries', 'cpu', 'python', 'interpreter', 'pytest'}
          or not value['version'].startswith('ffmpeg version ') or not value['binary'].startswith('/')
          or not value['python'] or not value['pytest'] or type(value['cpu']) is not int
          or not all(re.fullmatch(hex64, value[key]) for key in ('sha256', 'interpreter'))
          or not all(p.startswith('/') and re.fullmatch(hex64, h) for p, h in value['libraries'].items())
          or not all(any(Path(p).name.startswith(prefix) for p in value['libraries'])
                     for prefix in ('libavcodec.so.', 'libavutil.so.', 'libavformat.so.', 'ld-linux'))):
        raise ValueError('Incomplete FFmpeg build or loader identity')


def write(path, value):
    with path.open('x', encoding='utf8') as stream:
        json.dump(value, stream, sort_keys=True)


def local(group, directory):
    root = Path(__file__).resolve().parents[1]
    lifecycle = runpy.run_path(str(root / 'scripts/test-run.py'))
    job = f'zenptt-codec-{group}-{uuid4().hex}'
    work = directory / job
    work.mkdir()
    ownership = work / 'docker-ownership.json'
    override = os.environ.get('ZENPTT_LOCAL_' + group.upper() + '_IMAGE')
    tag = job + ':latest'
    lifecycle['prepare_named'](ownership, root, job, [] if override else [tag])
    failure = None
    try:
        builder = None if override else lifecycle['select_builder'](ownership)
        local_checks(root, group, directory, override, job, tag, builder)
    except BaseException as error:
        failure = error
        raise
    finally:
        try:
            lifecycle['cleanup'](ownership)
            work.rmdir()
        except Exception as error:
            if failure is None:
                raise
            print(f'Codec cleanup failed: {error}', file=sys.stderr)


def local_checks(root, group, directory, override, job, tag, builder):
    labels = ['--label', 'org.zenptt.test.run=' + job]
    if override:
        image = docker_image(override)
    else:
        iid = directory / (group + '.iid')
        recipe = ['-f', str(root / 'scripts/test-ffmpeg.Dockerfile')] if group == 'ffmpeg' else []
        subprocess.run(['docker', 'buildx', 'build', '--builder', builder, '--load', '--pull=false', '--iidfile', iid, '--tag', tag,
                        *labels, *recipe, root / 'headless'],
                       check=True, timeout=600)
        image = docker_image(iid.read_text().strip())
    base = ['docker', 'run', '--rm', *labels, '--network=none']
    if group == 'ffmpeg':
        # The input checkout is read-only; only the report directory is writable.
        cmd = [*base, *mount(root / 'headless', '/work/headless'), *mount(directory, '/reports', 'rw'),
               *mount(Path(__file__).resolve(), '/codec.py'), '-w', '/work', '-e', 'PYTHONPATH=/work/headless/src',
               image, 'python', '/codec.py', 'ffmpeg-tests']
    else:
        observed = opus_identity(image, labels)
        validate(group, observed)
        write(directory / 'opus-identity.json', observed)
        pcm = directory / 'linux-opus'
        pcm.mkdir()
        pcm.chmod(0o777)
        cmd = [*base, *mount(pcm, '/v5-native', 'rw'),
               *mount(root / 'scripts/test-headless-audio.py', '/test-audio.py'),
               *mount(root / 'scripts/test-headless-live.py', '/test.py'),
               *mount(root / 'examples/qrz_bot/assets/QRZ.pcm', '/audio/QRZ.pcm'),
               *mount(root / 'tests/local/check-v5-command.py', '/check-v5-command.py'),
               '-e', 'ZENPTT_V5_NATIVE_DIRECTORY=/v5-native', image, 'python', '/check-v5-command.py',
               'native', '/test-audio.py']
    subprocess.run(cmd, check=True, timeout=150)
    if group == 'opus':
        # Both runs use the immutable image whose layers/config the worker compares.
        capture = directory / 'linux-process'
        capture.mkdir()
        capture.chmod(0o777)
        with (directory / 'linux-process.log').open('xb') as log:
            subprocess.run([*base, *mount(capture, '/v5-native', 'rw'),
                            *mount(root / 'scripts/test-headless-signal.py', '/test-signal.py'),
                            *mount(root / 'examples/qrz_bot/qrz_bot.py', '/example/qrz_bot.py'),
                            *mount(root / 'tests/local/check-v5-command.py', '/check-v5-command.py'),
                            '-e', 'PYTHONPATH=/example:/app/src', '-e', 'ZENPTT_V5_NATIVE_DIRECTORY=/v5-native',
                            image, 'python', '/check-v5-command.py',
                            'native', '/test-signal.py'], stdout=log, stderr=subprocess.STDOUT, check=True, timeout=120)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['local', 'identity', 'ffmpeg-tests'])
    parser.add_argument('group', choices=GROUPS, nargs='?')
    parser.add_argument('--directory', type=Path)
    args = parser.parse_args()
    if args.action == 'ffmpeg-tests':
        current = identity('ffmpeg')
        validate('ffmpeg', current)
        write(Path('/reports/ffmpeg-identity.json'), current)
        subprocess.run([sys.executable, '-m', 'pytest', '--rootdir=.', '-p', 'no:cacheprovider',
                        '--junitxml=/reports/linux-ffmpeg.xml', *GROUPS['ffmpeg']], check=True, timeout=90)
    elif args.action == 'local':
        local(args.group, args.directory)
    elif args.action == 'identity':
        print(json.dumps(identity(args.group)))


if __name__ == '__main__':
    main()
