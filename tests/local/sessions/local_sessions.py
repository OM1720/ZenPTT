"""Run functional client observations against isolated local Linux services."""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import time
from uuid import UUID, uuid4

HERE = Path(__file__).resolve().parent
CASES = (
    "send:normal",
    "receive:normal",
    "receive:duplicate",
    "send:disconnect",
    "receive:disconnect",
)


BACKLOG = "receive:backlog"
FUNCTIONAL_PARTS = (BACKLOG,)
LOCAL_CASES = (*CASES, *FUNCTIONAL_PARTS)
BROWSER_SECCOMP = "cc3e61cabda6bbc1e53e54d27ba4d55a9d3be829b6dd1a596f4a7b31b1cc7849"
ANDROID_FUNCTIONAL_SECONDS = 420
TIMING_REPEATS = 5
CALIBRATION_DELAY_MS = 80
CALIBRATION_ACCURACY_MS = 20
TIMING_ARMS = (("a0", 0), ("a1", 0), ("delay", CALIBRATION_DELAY_MS))


async def worker(run):
    from full_job import session
    from urllib.request import urlopen
    import ssl

    config = json.loads((run / "local-job.json").read_bytes())
    witness = "/health?meter=" + config["id"]
    async with asyncio.timeout(20):
        while True:
            try:
                with urlopen(
                    "https://headless.test" + witness,
                    timeout=2,
                    context=ssl.create_default_context(),
                ) as response:
                    if json.load(response) == {"status": "ok"}:
                        break
            except OSError:
                pass
            await asyncio.sleep(0.2)
    address = "0.0.0.0" if config.get("local_browser") or config.get("local_android") else "127.0.0.1"
    if config.get("timing"):
        arms = TIMING_ARMS if config["timing"] == "calibrate" else (("measure", 0),)
        for index in range(TIMING_REPEATS):
            # Rotate arm order across trials to reduce order bias.
            order = index % len(arms)
            for arm, delay in (*arms[order:], *arms[:order]):
                await session(run, "wss://headless.test/ws", address, "send", "normal", config,
                              name=f"{index}-{arm}", calibration_delay_ms=delay)
        clock = time.get_clock_info("monotonic")
        (run / "monotonic-clock.json").write_text(json.dumps(dict(
            implementation=clock.implementation, resolution_ns=clock.resolution * 1_000_000_000,
        )))
    else:
        for key in config["sessions"]:
            role, case = key.split(":")
            await session(run, "wss://headless.test/ws", address, role, case, config)
    if config.get("local_android"):
        from full_proxy import Link
        from websockets.asyncio.server import serve

        link = Link(run / "originals", "wss://headless.test/ws", "normal", "send")
        try:
            async with serve(link.handle, address, 9781, subprotocols=["zenptt.v5"], compression=None):
                (run / "android-functional-ready").touch(exist_ok=False)
                async with asyncio.timeout(ANDROID_FUNCTIONAL_SECONDS):
                    while not (run / "android-functional-complete").exists():
                        await asyncio.sleep(0.05)
        finally:
            link.log.close()


def local(root, destination=None, web=False, windows_chrome=None, android=None, *, timing=False):
    job = uuid4().hex
    run = destination or root / "acceptance/artifacts/local-client-sessions" / job
    run.mkdir(parents=True)
    print(run, flush=True)
    lifecycle = runpy.run_path(str(root / "scripts/test-run.py"))
    ownership = run / "docker-ownership.json"
    result = dict(run_id=job, started_at=lifecycle["now"](), status="failed",
                  cleanup_errors=[], collection_errors=[], primary_error=None)
    try:
        code = run_session(root, run, job, web, windows_chrome, android, timing, lifecycle, result)
        result.update(json.loads((run / "result.json").read_bytes()))
        result["status"] = "passed" if not code else "failed"
        if code:
            result["primary_error"] = "One or more client observations failed"
    except (Exception, KeyboardInterrupt) as error:
        result["primary_error"] = str(error) or type(error).__name__
        print(f"Client session failed: {error}", file=sys.stderr)
    finally:
        probe = run / "www/test-audio/audio-render-probe.js"
        for action in (lambda: probe.unlink(missing_ok=True),
                       lambda: lifecycle["cleanup"](ownership) if ownership.exists() else None):
            try:
                action()
            except Exception as error:
                result["cleanup_errors"].append(str(error))
        if result["status"] == "passed" and destination is None and not result["cleanup_errors"]:
            try:
                lifecycle["prune"](run)
                result.pop("files", None)
            except (OSError, ValueError) as error:
                result["cleanup_errors"].append(str(error))
        result["cleanup_status"] = "failed" if result["cleanup_errors"] else "complete"
        result["cleaned"] = not result["cleanup_errors"]
        if result["cleanup_errors"] or result["collection_errors"]:
            result["status"] = "failed"
        result["finished_at"] = lifecycle["now"]()
        lifecycle["write"](run / "result.json", result)
    return int(result["status"] != "passed")


def run_session(root, run, job, web, windows_chrome, android, timing, lifecycle, result):
    public = runpy.run_path(str(root / "scripts/build-inputs.py"))
    sources = public["source_files"](root)
    def sha(value):
        return hashlib.sha256(public["canonical"](value)).hexdigest()
    (run / "originals").mkdir()
    subject = {
        n: h
        for n, h in sources.items()
        if n.startswith("headless/src/") or n == "headless/pyproject.toml"
    }
    config = dict(
        id=job,
        implementation="headless",
        build="headless:" + sha(subject),
        device="local-linux-headless",
        source_sha256=sha(sources),
        sessions=LOCAL_CASES,
    )
    result.update(build=config["build"], source_sha256=config["source_sha256"])
    if timing:
        config.update(timing=timing, sessions=(), repeats=TIMING_REPEATS,
                      calibration_delay_ms=CALIBRATION_DELAY_MS,
                      calibration_accuracy_ms=CALIBRATION_ACCURACY_MS)

    for name in (
        "processes.py",
        "full_job.py",
        "full_proxy.py",
        "full_meter.py",
        "meter.py",
        "common.py",
        "session_cases.json",
        "full_review.py",
        "native_pcm.py",
        "android_review.py",
    ):
        shutil.copyfile(HERE / name, run / name)
    shutil.copyfile(HERE / "headless_driver.py", run / "client_driver.py")
    shutil.copyfile(__file__, run / "local_sessions.py")
    tls = runpy.run_path(str(root / "scripts/headless-live-tls.py"))
    (run / "Caddyfile").write_bytes(
        tls["test_config"]((root / "Caddyfile").read_bytes().replace(b"\r\n", b"\n"))
    )
    (image,) = re.findall(
        r"(?m)^    image: (caddy:[^\s]+@sha256:[0-9a-f]{64})$",
        (root / "compose.yaml").read_text(),
    )
    spec = dict(
        services={
            "zenptt-server": dict(build=str(root / "server")),
            "caddy": dict(
                image=image,
                environment=dict(
                    ZENPTT_DOMAIN="headless.test", DIAGNOSTICS_MAX_BODY_BYTES="1048576"
                ),
                volumes=[str(run / "Caddyfile") + ":/etc/caddy/Caddyfile:ro"],
                networks={"default": dict(aliases=["headless.test"])},
                healthcheck=dict(
                    test=["CMD", "test", "-s", tls["ROOT_CERT"]],
                    interval="1s",
                    timeout="2s",
                    retries=30,
                ),
            ),
            "client": dict(
                build=str(root / "headless"),
                volumes=[str(run) + ":/run-data"],
                environment=dict(SSL_CERT_FILE="/run-data/root.crt", NO_PROXY="*"),
                command=["python", "/run-data/local_sessions.py", "--worker"],
            ),
        },
        networks={"default": {"internal": True}},
    )
    if not web and not android and not timing:
        boundary = run / 'boundaries'
        for subdir in ('server', 'traces'):
            (boundary / subdir).mkdir(parents=True)
            (boundary / subdir).chmod(0o777)
        boundary.chmod(0o777)
        observer = root / 'tests/local/observations/server-observer.py'
        spec['services']['zenptt-server'].update(
            command=['python', '/observer.py'],
            environment={'ZENPTT_SERVER_OBSERVER_DIRECTORY': '/boundary-server', 'ZENPTT_BUILD_ID': sha(sources)},
            volumes=[str(observer) + ':/observer.py:ro', str(boundary / 'server') + ':/boundary-server'])
        client = spec['services']['client']
        stage = HERE.parent / 'observations'
        driver = 'tests/local/observations/runner/bot-input-case.py'
        for name in (driver, 'tests/protocol_v5/policy.json'):
            client['volumes'].append(f'{root / name}:/workspace/{name}:ro')
        for bot, fault in {'echo': 'decode_loss', 'qrz': 'fragment'}.items():
            folder = boundary / 'bots' / bot
            folder.mkdir(parents=True)
            folder.chmod(0o777)
            profile = dict(media_protocol='zenptt.v5', job_id=job, source_sha256=sha(sources),
                           discovery_sha256=sources['tests/protocol_v5/discovery.json'],
                           peer_source_sha256=sources['scripts/test-headless-live.py'],
                           bot=bot, fault=fault, frames=2, completion='closed-input-outcome',
                           channel='BotInput', url='wss://headless.test/ws',
                           total_ms=60000, cleanup_ms=5000, record_limit=1024)
            (folder / 'profile.json').write_text(json.dumps(profile))
            spec['services'][bot] = dict(image='zenptt-local-session-' + job + '-client',
                command=['python', '-m', 'zenptt_headless.echo_supervisor'] if bot == 'echo'
                        else ['python', '/example/qrz_bot.py'],
                environment=dict(PYTHONPATH='/test-hooks:/app/src', ZENPTT_TEST_JOB=job,
                    ZENPTT_V5_INPUT_FAULT=fault, ZENPTT_V5_OBSERVER_RECORD_LIMIT=str(profile['record_limit']),
                    ZENPTT_TEST_OUTCOME_FILE='/bot-result/outcome.json', ZENPTT_CHANNEL=profile['channel'],
                    ZENPTT_SERVER_URL='ws://zenptt-server:8000/ws', ZENPTT_PCM_PATH='/audio/QRZ.pcm',
                    ZENPTT_ECHO_CONTROL_URL='ws://zenptt-server:8000/internal/echo/control'),
                volumes=[str(folder) + ':/bot-result', str(stage / 'bot-input-sitecustomize.py') + ':/test-hooks/sitecustomize.py:ro',
                         str(stage / 'bot-input-observer.py') + ':/observer/bot-input-observer.py:ro',
                         str(root / 'scripts/headless-test-hooks.py') + ':/base-hooks/headless-test-hooks.py:ro',
                         str(root / 'examples/qrz_bot/qrz_bot.py') + ':/example/qrz_bot.py:ro',
                         str(root / 'examples/qrz_bot/assets/QRZ.pcm') + ':/audio/QRZ.pcm:ro'])
        for script in ('test-headless-live.py', 'test-headless-boundaries.py'):
            client['volumes'].append(str(root / 'scripts' / script) + ':/' + script + ':ro')
    if android:
        from android_driver import environment

        public["verify_apks"](root, android.apk_provenance)
        provenance = json.loads(android.apk_provenance.read_bytes())
        android_properties = (root / "android/gradle.properties").read_text().splitlines()
        test_api, = (line.partition("=")[2] for line in android_properties if line.startswith("zenptt.android.testApi="))
        identity = environment(android.adb, android.serial, android.android_registration, provenance, test_api)
        discovery = json.loads((root / "tests/protocol_v5/discovery.json").read_bytes())
        config.update(
            implementation="android", local_android=True,
            build="android:" + provenance["artifacts"]["application"]["sha256"],
            device="android-local-emulator:" + sha(identity), android_environment=identity,
            android_apks=provenance["artifacts"], repository=str(root),
            local_instrumentation=sorted(discovery["local_required"]["android-instrumentation"]),
            android=dict(adb=str(android.adb), serial=android.serial,
                         registration=str(android.android_registration), sdk=str(android.android_sdk),
                         grpc_python=str(android.grpc_python)),
        )
        android_files = ("android_driver.py", "android_audio.py", "acceptance_controller.py")
        if android.android_timing:
            config.update(android_timing=android.android_timing, sessions=("send:normal",),
                          local_instrumentation=[])
            android_files += ("android_timing.py",)
        if android.android_followup:
            mode = android.android_followup
            config.update(android_followup=mode, sessions=(
                "receive:normal" if mode in ("sleep-receive", "locked") else "send:normal",),
                local_instrumentation=[])
            android_files += ("android_followup.py", "android_timing.py")
        for name in android_files:
            shutil.copyfile(HERE / name, run / name)
        shutil.copyfile(HERE.parent / 'observations/runner/android-playback-reader.py', run / 'android-playback-reader.py')
        shutil.copyfile(HERE / "browser_driver.py", run / "client_driver.py")
        spec["networks"]["loopback"] = {}
        spec["services"]["client"]["networks"] = {"default": {}, "loopback": {}}
        spec["services"]["client"]["ports"] = ["127.0.0.1::9781"]
    if web:
        if windows_chrome:
            windows_chrome = windows_chrome.resolve(strict=True)
            # Obtain the same lockfile-installed automation client as the Web build.
            image_id = subprocess.check_output(
                [
                    "docker",
                    "image",
                    "inspect",
                    "--format",
                    "{{.Id}}",
                    os.environ.get("ZENPTT_LOCAL_WEB_BUILD_IMAGE", "zenptt-web-build"),
                ],
                text=True,
                timeout=30,
            ).strip()
            subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network=none",
                    "-v",
                    str(run) + ":/run-data",
                    image_id,
                    "cp",
                    "-R",
                    "/app/node_modules/playwright-core",
                    "/run-data/",
                ],
                check=True,
                timeout=180,
            )
        else:
            image_id = os.environ["ZENPTT_LOCAL_CHROME_IMAGE"]
            seccomp = Path(os.environ["ZENPTT_LOCAL_CHROME_SECCOMP"]).resolve(
                strict=True
            )
            if (
                not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id)
                or public["digest"](seccomp) != BROWSER_SECCOMP
            ):
                raise ValueError(
                    "Select an immutable local Chrome image and the reviewed Playwright seccomp profile"
                )
        dist = run / "www"
        # The Chrome gate can temporarily mount its own observer here. The
        # session installs a separately bound observer below.
        web_dist = Path(os.environ.get("ZENPTT_LOCAL_WEB_DIST") or root / "web/dist")
        shutil.copytree(web_dist, dist, ignore=shutil.ignore_patterns("test-audio"))
        artifacts = {
            "web/dist/" + p.relative_to(dist).as_posix(): public["digest"](p)
            for p in sorted(dist.rglob("*"))
            if p.is_file()
        }
        probe = run / "audioRenderProbe.mts"
        shutil.copyfile(root / "web/tests/audioRenderProbe.ts", probe)
        shutil.copyfile(root / "web/src/audio/Resampler.ts", run / "resampler.mts")
        module = dist / "test-audio/audio-render-probe.js"
        module.parent.mkdir()
        with module.open("xb") as output:
            subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network=none",
                    "-v",
                    str(probe) + ":/probe.mts:ro",
                    image_id,
                    "node",
                    "--input-type=module",
                    "-e",
                    "import {audioRenderProbeSource} from '/probe.mts'; process.stdout.write(audioRenderProbeSource)",
                ],
                stdout=output,
                check=True,
                timeout=45,
            )
        if windows_chrome:
            from sys import getwindowsversion

            version = subprocess.check_output(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "$input | ForEach-Object { (Get-Item -LiteralPath $_).VersionInfo.ProductVersion }",
                ],
                input=str(windows_chrome),
                text=True,
                timeout=15,
            ).strip()
            if not re.fullmatch(r"\d+(?:\.\d+){3}", version):
                raise ValueError("Missing installed Windows Chrome version")
            dll = windows_chrome.parent / version / "chrome.dll"
            w = getwindowsversion()
            release = f"{w.major}.{w.minor}.{w.build}"
            device = (
                "web-windows-chrome:"
                + sha([release, public["digest"](dll)])
                + ":"
                + public["digest"](windows_chrome)
            )
        else:
            chrome = subprocess.check_output(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network=none",
                    image_id,
                    "sha256sum",
                    "/opt/google/chrome/chrome",
                ],
                text=True,
                timeout=30,
            ).split()[0]
            device = "web-linux-chrome:" + image_id.split(":")[1] + ":" + chrome
        config.update(
            local_browser=True,
            implementation="web",
            build="web:" + sha(artifacts),
            device=device,
            web_artifacts=artifacts,
            browser_image=image_id,
        )
        shutil.copyfile(HERE / "web_receiver.mjs", run / "web_receiver.mjs")
        shutil.copyfile(HERE / "browser_driver.py", run / "client_driver.py")
        cfg = run / "Caddyfile"
        raw = cfg.read_bytes()
        site = raw[raw.index(b"{$ZENPTT_DOMAIN} {") :]
        site_host = b"http://127.0.0.1:8080" if windows_chrome else b"browser.test"
        fallback = b"\n\t\thandle {"
        if site.count(fallback) != 1:
            raise ValueError("Expected the production Caddy fallback route")
        cfg.write_bytes(
            raw
            + b"\n"
            + site.replace(b"{$ZENPTT_DOMAIN}", site_host).replace(
                fallback,
                b"\n\t\thandle /ws {\n\t\t\treverse_proxy client:9781\n\t\t}\n"
                + fallback,
            )
        )
        caddy = spec["services"]["caddy"]
        caddy["volumes"].append(str(dist) + ":/srv/web:ro")
        caddy["networks"]["default"]["aliases"].append("browser.test")
        if windows_chrome:
            # Docker publishes host ports only on a non-internal bridge. Only Caddy joins it.
            spec["networks"]["loopback"] = {}
            caddy["networks"]["loopback"] = {}
            caddy["ports"] = ["127.0.0.1::8080"]
        else:
            spec["services"]["browser"] = dict(
                image=image_id,
                init=True,
                user="10001:10001",
                cap_drop=["ALL"],
                cap_add=["SYS_CHROOT"],
                security_opt=["no-new-privileges", "seccomp=" + str(seccomp)],
                volumes=[str(run) + ":/run-data"],
                environment=dict(HOME="/tmp/chrome-user", NO_PROXY="*"),
                command=["node", "/run-data/web_receiver.mjs"],
            )
    # Budget the series from its assigned cases. Individual readiness, membership
    # and observer operations retain their own finite deadlines.
    catalog = json.loads((run / "session_cases.json").read_bytes())["cases"]
    observer_timeout = 60 + sum(c["max_seconds"] for c in catalog
                                if c["role"] + ":" + c["id"] in config["sessions"])
    if config.get("android_followup", "").startswith("sleep-"):
        observer_timeout += 660
    (run / "local-job.json").write_text(json.dumps(config))
    compose = run / "compose.json"
    compose.write_text(json.dumps(spec))
    command = [
        "docker",
        "compose",
        "-p",
        "zenptt-local-session-" + job,
        "-f",
        str(compose),
    ]
    ownership = run / "docker-ownership.json"
    lifecycle["prepare"](ownership, root, "zenptt-local-session-" + job, command[1:])
    try:
        builder = lifecycle["select_builder"](ownership, compose=True)
        subprocess.run(
            [*command, "build", "--builder", builder, "zenptt-server", "client"], check=True, timeout=600
        )
        subprocess.run(
            [
                *command,
                "up",
                "--no-build",
                "-d",
                "--wait",
                "--wait-timeout",
                "60",
                "zenptt-server",
                "caddy",
            ],
            check=True,
            timeout=600,
        )
        project = command[command.index("-p") + 1]
        tags = {
            "client": project + "-client",
            "server": project + "-zenptt-server",
            "caddy": image,
        }
        config["images"] = {
            service: subprocess.check_output(
                ["docker", "image", "inspect", "--format", "{{.Id}}", tag],
                text=True,
                timeout=20,
            ).strip()
            for service, tag in tags.items()
        }
        subprocess.run(
            [*command, "cp", "caddy:" + tls["ROOT_CERT"], str(run / "root.crt")],
            check=True,
            timeout=25,
        )
        if android:
            subprocess.run([*command, "up", "--no-build", "-d", "client"], check=True, timeout=60)
            host = subprocess.check_output([*command, "port", "client", "9781"], text=True, timeout=20).strip()
            if not re.fullmatch(r"127\.0\.0\.1:[1-9][0-9]{0,4}", host):
                raise ValueError("Expected a loopback Android proxy")
            subprocess.run([sys.executable, str(run / "android_driver.py"), str(run), host.split(":")[-1], str(observer_timeout)],
                           check=True, timeout=observer_timeout + ANDROID_FUNCTIONAL_SECONDS + 45)
            subprocess.run([*command, "wait", "client"], check=True, timeout=60)
        elif windows_chrome:
            host = subprocess.check_output(
                [*command, "port", "caddy", "8080"], text=True, timeout=20
            ).strip()
            if not re.fullmatch(r"127\.0\.0\.1:[1-9][0-9]{0,4}", host):
                raise ValueError(
                    f"Expected a published IPv4 loopback browser route, got {host!r}"
                )
            config["browser_origin"] = "http://" + host
            (run / "local-job.json").write_text(json.dumps(config))
            subprocess.run(
                [*command, "up", "--no-build", "-d", "client"], check=True, timeout=60
            )
            subprocess.run(
                [
                    "node",
                    "--experimental-strip-types",
                    str(run / "web_receiver.mjs"),
                    str(run),
                    str(windows_chrome),
                ],
                check=True,
                timeout=observer_timeout,
            )
            subprocess.run([*command, "wait", "client"], check=True, timeout=60)
            config["images"]["web_driver"] = image_id
        elif web:
            subprocess.run(
                [*command, "up", "--no-build", "-d", "client", "browser"],
                check=True,
                timeout=60,
            )
            for service in ("browser", "client"):
                subprocess.run([*command, "wait", service], check=True, timeout=observer_timeout)
            config["images"]["browser"] = image_id
        else:
            subprocess.run(
                [*command, "run", "--no-deps", "--rm", "-T", "client"],
                check=True,
                timeout=600,
            )
        if config['implementation'] == 'headless' and not timing:
            subprocess.run([*command, 'run', '--no-deps', '--rm', '-T',
                            '-e', 'ZENPTT_BOUNDARY_DIRECTORY=/run-data/boundaries',
                            '-e', 'ZENPTT_DEBUG_TRACE_DIRECTORY=/run-data/boundaries/traces',
                            '-e', 'ZENPTT_DEBUG_RUN_ID=' + str(UUID(job)),
                            '-e', 'ZENPTT_DEBUG_SOURCE_SHA256=' + sha(sources),
                            '-e', 'ZENPTT_DEBUG_METHOD_SHA256=' + sources['scripts/test-headless-boundaries.py'],
                            'client', 'python', '/test-headless-boundaries.py', '--functional-only'],
                           check=True, timeout=120)
            for bot in ('echo', 'qrz'):
                folder = '/run-data/boundaries/bots/' + bot
                subprocess.run([*command, 'up', '--no-build', '-d', bot], check=True, timeout=60)
                try:
                    subprocess.run([*command, 'run', '--no-deps', '--rm', '-T', 'client', 'python',
                                    '/workspace/' + driver, '--profile', folder + '/profile.json',
                                    '--peer-source', '/test-headless-live.py', '--output', folder + '/driver'],
                                   check=True, timeout=90)
                finally:
                    subprocess.run([*command, 'stop', bot], check=True, timeout=30)
                    with (boundary / 'bots' / bot / 'bot.log').open('xb') as log:
                        subprocess.run([*command, 'logs', '--no-color', bot], stdout=log, check=True, timeout=20)
        with (run / "services.log").open("xb") as log:
            subprocess.run(
                [*command, "logs", "--no-color", "zenptt-server", "caddy"],
                stdout=log,
                check=True,
                timeout=20,
            )
        witness = ("/health?meter=" + job).encode()
        lines = (run / "services.log").read_bytes().splitlines()
        if not all(
            any(witness in line and line.startswith(prefix) for line in lines)
            for prefix in (b"zenptt-server", b"caddy")
        ):
            raise ValueError("Missing matching Caddy and backend health witnesses")
    finally:
        try:
            if not (run / "services.log").exists():
                with (run / "services.log").open("xb") as log:
                    subprocess.run(
                        [*command, "logs", "--no-color"],
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        check=True,
                        timeout=20,
                    )
        except (OSError, subprocess.SubprocessError) as error:
            result["collection_errors"].append(str(error))
        finally:
            try:
                lifecycle["cleanup"](ownership)
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                result["cleanup_errors"].append(str(error))
    if sources != public["source_files"](root):
        raise ValueError("Local client session inputs changed during execution")
    if config['implementation'] == 'headless' and not timing:
        archive = shutil.make_archive(str(run / 'functional-boundaries'), 'zip', boundary)
        method = runpy.run_path(str(root / 'scripts/test-headless-boundaries.py'))
        method['local_originals'](root, archive, config['source_sha256'], sources, job)
    from full_review import fact, trial

    results = {}
    for key in config["sessions"]:
        folder = run / "originals" / key.replace(":", "-")

        def assess():
            if (folder / "case-error.json").exists():
                raise ValueError(
                    "Endpoint execution failed; see case-error.json and driver/meter logs"
                )
            return trial(
                lambda leaf: (folder / leaf).read_bytes(),
                *key.split(":"),
                implementation=config["implementation"],
            )

        results[key] = fact(assess)
    files = [
        *([run / 'android-after.json', run / 'android-functional.log',
           *sorted((run / 'android-codec-current').glob('*.json'))] if android else []),
        *([run / "functional-boundaries.zip"] if config["implementation"] == "headless" and not timing else []),
        *([run / "monotonic-clock.json"] if timing else []),
        *sorted(run.glob("*.py")),
        *sorted(run.glob("*.mjs")),
        *sorted(run.glob("*.mts")),
        *(
            run / name
            for name in (
                "Caddyfile",
                "compose.json",
                "local-job.json",
                "session_cases.json",
                "services.log",
            )
        ),
        *sorted((run / "originals").rglob("*")),
    ]
    report = dict(
        schema=2,
        **config,
        cases=results,
        cleaned=True,
        files={
            p.relative_to(run).as_posix(): public["digest"](p)
            for p in files
            if p.is_file()
        },
    )
    if timing:
        from common import FRAME_DURATION_MS
        from full_review import observe_timing

        arms = TIMING_ARMS if timing == "calibrate" else (("measure", 0),)
        samples = []
        for index in range(TIMING_REPEATS):
            sample = {}
            for arm, _ in arms:
                folder = run / "originals" / f"{index}-{arm}"
                sample[arm] = observe_timing(lambda name: (folder / name).read_bytes())
            samples.append(sample)
        measurement = dict(samples=samples, clock=json.loads((run / "monotonic-clock.json").read_bytes()))
        if timing == "calibrate":
            aa = [sample["a1"]["latency_ms"] - sample["a0"]["latency_ms"] for sample in samples]
            effects = [sample["delay"]["latency_ms"]
                       - (sample["a0"]["latency_ms"] + sample["a1"]["latency_ms"]) / 2 for sample in samples]
            applied = [sample["delay"]["applied_ms"] for sample in samples]
            passed = all(abs(delta) <= CALIBRATION_ACCURACY_MS for delta in aa)
            passed &= all(sample["a0"]["applied_ms"] == sample["a1"]["applied_ms"] == 0
                          for sample in samples)
            passed &= all(abs(effect - CALIBRATION_DELAY_MS) <= CALIBRATION_ACCURACY_MS
                           and abs(delay - CALIBRATION_DELAY_MS) <= CALIBRATION_ACCURACY_MS
                           for effect, delay in zip(effects, applied))
            measurement.update(aa_ms=aa, effects_ms=effects, calibration_passed=passed)
            print(f"Timing calibration: {passed}. Known hold effects (ms): {effects}")
        else:
            gaps = [gap for sample in samples for gap in sample["measure"]["source_gaps_ms"]]
            passed = all(sample["measure"]["source_gaps_ms"] for sample in samples)
            for sample in samples:
                elapsed = 0
                next_slot = FRAME_DURATION_MS
                for gap in sample["measure"]["source_gaps_ms"]:
                    elapsed += gap
                    passed &= elapsed >= next_slot
                    if elapsed - next_slot >= FRAME_DURATION_MS // 2:
                        next_slot = elapsed
                    next_slot += FRAME_DURATION_MS
            measurement.update(source_frame_pacing_passed=passed)
            print(f"Source frame pacing: {passed}. Source gaps (ms): {gaps}")
        report["measurement"] = measurement
    if config.get("android_timing"):
        from android_timing import capture_pacing, grant_cue, qualify_clock

        observed = run / "originals" / "send-normal"
        control = qualify_clock(json.loads((observed / "android-clock-controls.json").read_bytes()))
        cue = grant_cue((observed / "android-output.s16le").read_bytes(),
                        2 if config["android_timing"] == "calibrate" else 1)
        measurement = dict(clock=control, grant_cue=cue,
                           passed=control["passed"] and cue["passed"] and results["send:normal"].get("case_status") == "pass")
        if config["android_timing"] == "measure" and measurement["passed"]:
            pacing = capture_pacing(json.loads((observed / "android-native.json").read_bytes()))
            measurement.update(pacing=pacing, passed=pacing["passed"])
        report["measurement"] = measurement
    if config.get("android_followup"):
        from android_followup import review

        key, = config["sessions"]
        folder = run / "originals" / key.replace(":", "-")
        report["followup"] = fact(lambda: review(folder, config["android_followup"], results[key]))
        passed = report["followup"].get("passed") is True
    lifecycle["write"](run / "result.json", report)
    if config.get("android_timing"):
        print(f"Android timing {config['android_timing']}: {measurement['passed']}")
        return int(not measurement["passed"])
    if config.get("android_followup"):
        print(f"Android {config['android_followup']}: {passed}")
        return int(not passed)
    if timing:
        return int(not passed)
    print({k: v.get("case_status", v.get("status")) for k, v in results.items()})
    return int(any(v.get("case_status") != "pass" for v in results.values()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--timing", choices=("calibrate", "measure"), help="Run isolated Headless timing")
    parser.add_argument(
        "--directory", type=Path, help="Fresh directory under acceptance/artifacts"
    )
    parser.add_argument(
        "--web", action="store_true", help="Observe the matching Linux Chrome receiver"
    )
    parser.add_argument(
        "--windows-chrome",
        type=Path,
        help="Observe this installed Windows Chrome receiver",
    )
    parser.add_argument("--android", action="store_true")
    parser.add_argument("--android-timing", choices=("calibrate", "measure"))
    parser.add_argument("--android-followup", choices=("sleep-send", "sleep-receive", "queued", "locked"))
    parser.add_argument("--adb", type=Path)
    parser.add_argument("--serial")
    parser.add_argument("--android-registration", type=Path)
    parser.add_argument("--android-sdk", type=Path)
    parser.add_argument("--grpc-python", type=Path)
    parser.add_argument("--apk-provenance", type=Path)
    args = parser.parse_args()
    if args.timing and (args.android or args.web or args.windows_chrome):
        parser.error("Timing mode requires the Headless client")
    if args.android_timing and not args.android:
        parser.error("Android timing requires --android")
    if args.android_followup and (not args.android or args.android_timing):
        parser.error("Android follow-up requires --android without --android-timing")
    if args.android:
        if args.web or args.windows_chrome or not all((args.adb, args.serial, args.android_registration,
                                                       args.android_sdk, args.grpc_python, args.apk_provenance)):
            parser.error("Android requires its installed APK provenance, serial, SDK, adb, gRPC Python and registration")
        for name in ("adb", "android_registration", "android_sdk", "grpc_python", "apk_provenance"):
            setattr(args, name, getattr(args, name).resolve(strict=True))
    if args.worker:
        asyncio.run(worker(Path("/run-data")))
    else:
        root = HERE.parents[2]
        directory = args.directory.resolve() if args.directory else None
        if directory and not directory.is_relative_to(
            (root / "acceptance/artifacts").resolve()
        ):
            parser.error("Select a fresh directory under acceptance/artifacts")
        sys.exit(
            local(
                root,
                directory,
                args.web or bool(args.windows_chrome),
                args.windows_chrome,
                args if args.android else None,
                timing=args.timing,
            )
        )
