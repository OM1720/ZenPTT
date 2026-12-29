"""Private operator and Docker collector control over a container-local socket."""

import argparse
import asyncio
import hashlib
import json
import os
import socket
import struct
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from .settings import Settings

MAX_COMMAND_BYTES = 2 * 1024 * 1024


def socket_path(directory: Path) -> Path:
    key = hashlib.sha256(os.fsencode(directory.resolve())).hexdigest()[:20]
    return Path("/tmp") / f"zenptt-diagnostics-{key}.sock"


@asynccontextmanager
async def control_server(store):
    if sys.platform != "linux":
        yield
        return

    async def handle(reader, writer):
        try:
            async with asyncio.timeout(15):
                size, = struct.unpack("!I", await reader.readexactly(4))
                if size > MAX_COMMAND_BYTES:
                    raise ValueError("Command too large")
                command = json.loads(await reader.readexactly(size))
                action = command.pop("action")
                if action in ("on", "off", "status") and not command:
                    result = await asyncio.to_thread(store.operator, action)
                elif action == "service":
                    await asyncio.to_thread(store.save_service, **command)
                    result = {"saved": True}
                else:
                    raise ValueError("Unknown command")
                writer.write(json.dumps({"result": result}).encode() + b"\n")
                await writer.drain()
        except Exception as error:
            writer.write(json.dumps({"error": type(error).__name__}).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    path = socket_path(store.directory)
    path.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(handle, path)
    path.chmod(0o600)
    try:
        async with server:
            yield
    finally:
        path.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("on", "off", "status", "service"))
    args = parser.parse_args()
    command = {"action": args.action}
    if args.action == "service":
        command.update(json.loads(sys.stdin.buffer.read(MAX_COMMAND_BYTES + 1)))
    data = json.dumps(command).encode()
    if len(data) > MAX_COMMAND_BYTES:
        parser.error("Command too large")
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(20)
        connection.connect(str(socket_path(Settings().diagnostics_directory)))
        connection.sendall(struct.pack("!I", len(data)) + data)
        with connection.makefile("rb") as response:
            reply = json.load(response)
    if "error" in reply:
        parser.exit(1, f"Diagnostics control failed: {reply['error']}\n")
    print(json.dumps(reply["result"], separators=(",", ":")))


if __name__ == "__main__":
    main()
