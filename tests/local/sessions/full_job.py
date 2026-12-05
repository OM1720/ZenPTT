"""Run one local client session with an independent endpoint."""

import asyncio
from contextlib import nullcontext
import json
import sys
import traceback
import uuid

import processes
from common import save
from full_proxy import Link
from websockets.asyncio.server import serve


async def session(run, server_url, address, role, case, config, *, name=None, calibration_delay_ms=0):
    path = run / "originals" / (name or role + "-" + case)
    path.mkdir()
    channel = "M" + uuid.uuid4().hex[:12].upper()
    if config.get("local_android"):
        channel = "ACCEPT." + uuid.uuid4().hex.upper()
    local_android = config.get("local_android")
    link = Link(path, server_url, case, role, calibration_delay_ms=calibration_delay_ms)
    rules = json.loads((run / "session_cases.json").read_bytes())["cases"]
    spec = next(c for c in rules if c["id"] == case and c["role"] == role)
    followup = config.get("android_followup", "")

    def command(script, selected_role, url):
        return [
            sys.executable,
            "-B",
            str(run / script),
            "--role",
            selected_role,
            "--url",
            url,
            "--channel",
            channel,
            "--path",
            str(path),
            "--case",
            case,
            "--arm",
            "A",
            "--observer",
            "unused",
        ]

    async def handle(client):
        if followup != "queued":
            await link.handle(client)
            return
        offline = path / "link-offline"
        if offline.exists():
            await client.close(code=1011, reason="Android queued PTT control")
            return
        task = asyncio.create_task(link.handle(client))
        try:
            while not task.done():
                if offline.exists():
                    await client.close(code=1011, reason="Android queued PTT control")
                    break
                await asyncio.wait({task}, timeout=0.025)
            await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    try:
        async with serve(
            handle if followup == "queued" else link.handle,
            address,
            9781 if config.get("local_browser") or config.get("local_android") else 0,
            subprotocols=["zenptt.v5"],
            compression=None,
            close_timeout=0.2,
            ping_interval=None,
            max_size=65536,
        ) as proxy:
            url = f"ws://{address}:{proxy.sockets[0].getsockname()[1]}/ws"
            if config.get("local_browser"):
                url = config.get("browser_origin", "https://browser.test").replace("http", "ws", 1) + "/ws"
            if config.get("local_android"):
                url = "ws://127.0.0.1:18080"
            save(
                path / "assignment.json",
                dict(
                    job=config["id"],
                    role=role,
                    case=case,
                    url=url,
                    channel=channel,
                    build=config["build"],
                    device=config["device"],
                    bursts=2 if followup == "sleep-send" else spec["bursts"],
                    completion="final-burst",
                ),
            )
            # Android is already owned by the host driver. There is no second
            # process to proxy its completion or race native teardown.
            owner = nullcontext() if local_android else processes.child(
                command("client_driver.py", role, url), path / "driver.log")
            with owner as driver:
                peer = await processes.ready(path / "peer-ready.json", driver,
                                             660 if followup.startswith("sleep-") else 90)
                if any(
                    peer.get(k) != v
                    for k, v in dict(
                        role=role,
                        url=url,
                        channel=channel,
                        build=config["build"],
                        device=config["device"],
                    ).items()
                ):
                    raise ValueError("Device identity/readiness mismatch")
                with processes.child(
                    command(
                        "full_meter.py",
                        "receive" if role == "send" else "send",
                        server_url,
                    ),
                    path / "meter.log",
                ) as meter:
                    ready = await processes.ready(path / "meter-ready.json", meter, 8)
                    if peer["incarnation"] != ready["incarnation"]:
                        raise ValueError("Incarnation mismatch")
                    save(path / "go.json", dict(ready=True))
                    meter_done = "meter-source-done.json" if role == "receive" else "meter-output-done.json"
                    async with asyncio.timeout(spec["max_seconds"]):
                        client_result = await processes.ready(path / "client-done.json", driver, spec["max_seconds"])
                        meter_result = await processes.ready(path / meter_done, meter, spec["max_seconds"])
                        if not client_result.get("burst_id") or client_result["burst_id"] != meter_result["burst_id"]:
                            raise ValueError("Client and meter completed different bursts")
                    save(path / "stop.json", dict(stop=True))
                    if local_android:
                        await processes.ready(path / "browser-finished.json", None, 45)
                    for proc in (driver, meter):
                        if proc is None:
                            continue
                        if await asyncio.to_thread(proc.wait, 5):
                            raise RuntimeError(
                                "Endpoint failed; inspect preserved driver/meter log"
                            )
    except Exception:
        save(path / "case-error.json", dict(traceback=traceback.format_exc()))
    finally:
        link.log.close()
