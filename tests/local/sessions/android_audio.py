"""Record the emulator's public gRPC audio stream in an isolated Python environment."""

import hashlib
import importlib.metadata
import json
from pathlib import Path
import sys
import threading
import time

import grpc


def read_stop_request(path, deadline, active):
    while True:
        try:
            return json.loads(path.read_bytes())
        except FileNotFoundError:
            if not active() or time.monotonic() >= deadline:
                return None
        except PermissionError:
            # Windows can briefly deny a read just after atomic publication.
            if not active() or time.monotonic() >= deadline:
                raise
        time.sleep(.02)


def record(folder, settings):
    proto = Path(settings["sdk"]) / "emulator/lib/emulator_controller.proto"
    sys.path.insert(0, str(proto.parent))
    try:
        messages, service = grpc.protos_and_services(proto.name)
    finally:
        sys.path.pop(0)

    registration = dict(line.split("=", 1) for line in Path(settings["registration"]).read_text().splitlines() if "=" in line)
    if "emulator-" + registration["port.serial"] != settings["serial"]:
        raise ValueError("gRPC registration belongs to another emulator")
    channel = grpc.insecure_channel("127.0.0.1:" + registration["grpc.port"])
    stream = service.EmulatorControllerStub(channel).streamAudio(
        messages.AudioFormat(samplingRate=48000, channels=messages.AudioFormat.Mono,
                             format=messages.AudioFormat.AUD_FMT_S16),
        metadata=(("authorization", "Bearer " + registration["grpc.token"]),), timeout=45,
    )
    packets, errors = [], []

    def receive():
        try:
            with (folder / "android-output.s16le").open("xb") as output:
                for packet in stream:
                    if packet.format.samplingRate != 48000 or len(packet.audio) % 2:
                        raise ValueError("Unexpected emulator audio format")
                    output.write(packet.audio)
                    packets.append(dict(timestamp_us=packet.timestamp, bytes=len(packet.audio)))
                    if output.tell() > 48000 * 2 * 45:
                        raise ValueError("Emulator audio capture exceeded its bound")
        except grpc.RpcError as error:
            errors.append(error.code().name)
        except Exception as error:
            errors.append(type(error).__name__ + ": " + str(error))

    thread = threading.Thread(target=receive)
    thread.start()
    (folder / "audio-ready.json").write_text(json.dumps(dict(ready=True)))
    deadline = time.monotonic() + 40
    try:
        stop = read_stop_request(folder / "audio-stop.json", deadline, thread.is_alive)
        intentional = stop is not None
        postroll = stop.get("postroll_samples", 0) if intentional else 0
        if type(postroll) is not int or postroll < 0:
            raise ValueError("Invalid audio drain sample count")
        drain_packet = len(packets)
        while (thread.is_alive() and time.monotonic() < deadline
               and sum(p["bytes"] for p in packets[drain_packet:]) < postroll * 2):
            time.sleep(.02)
    finally:
        stream.cancel()
        thread.join(5)
        channel.close()
    if thread.is_alive():
        raise RuntimeError("Emulator audio reader did not close")
    raw = (folder / "android-output.s16le").read_bytes()
    report = dict(format="s16le/48000/mono", sha256=hashlib.sha256(raw).hexdigest(), samples=len(raw)//2,
                  packets=packets, closed=True, stop_requested=intentional, rpc_end=errors,
                  drain_packet=drain_packet, postroll_samples=postroll,
                  proto_sha256=hashlib.sha256(proto.read_bytes()).hexdigest(),
                  grpc_version=importlib.metadata.version("grpcio"))
    (folder / "android-output.json").write_text(json.dumps(report, indent=2))
    if (not intentional or errors != ["CANCELLED"] or not raw
            or sum(p["bytes"] for p in packets[drain_packet:]) < postroll * 2):
        raise ValueError("Incomplete independent emulator audio capture")


if __name__ == "__main__":
    record(Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_bytes())["android"])
