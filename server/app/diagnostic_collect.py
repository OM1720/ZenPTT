"""Read Docker logs on the host without exposing its socket to application containers."""

import argparse
import calendar
import hashlib
import json
import re
import subprocess
import time
from pathlib import Path

SERVICES = ("zenptt-server", "caddy", "echo-supervisor")
SEGMENT_BYTES = 256 * 1024
TIMESTAMP = re.compile(rb"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?Z ")


def timestamp_ns(line):
    match = TIMESTAMP.match(line)
    if not match:
        raise ValueError("Docker log line has no timestamp")
    base, fraction = match.groups()
    return calendar.timegm(time.strptime(base.decode(), "%Y-%m-%dT%H:%M:%S")) * 10**9 + int(
        (fraction or b"0").ljust(9, b"0")
    )


def redact_caddy(line):
    stamp, _, message = line.partition(b" ")
    try:
        record = json.loads(message)
    except ValueError:
        return stamp + b' {"event":"caddy_unstructured"}\n'
    if not isinstance(record, dict):
        return stamp + b' {"event":"caddy_unstructured"}\n'
    output = {key: record[key] for key in ("level", "duration", "status", "size")
              if type(record.get(key)) in (int, float) or key == "level" and record.get(key) in (
                  "debug", "info", "warn", "error", "dpanic", "panic", "fatal")}
    request = record.get("request")
    if isinstance(request, dict):
        uri = request.get("uri")
        path = uri.partition("?")[0] if isinstance(uri, str) else None
        output["path"] = path if path in ("/", "/web/", "/health", "/ws", "/diagnostics",
                                           "/diagnostics/policy", "/app/latest", "/app/download") else "other"
    return stamp + b" " + json.dumps(output, separators=(",", ":")).encode() + b"\n"


class Collector:
    def __init__(self, directory, compose_args=("--env-file", "server.env")):
        self.directory = directory
        self.compose_args = compose_args

    def docker(self, *args, data=b"", logs=False):
        result = subprocess.run(("docker", *args), cwd=self.directory, input=data, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT if logs else None, timeout=25, check=True)
        return result.stdout

    def compose(self, *args, data=b""):
        return self.docker("compose", *self.compose_args, *args, data=data)

    def control(self, action, **data):
        return json.loads(self.compose("exec", "-T", "zenptt-server", "python", "-m", "app.diagnostic_policy",
                                       action, data=json.dumps(data).encode() if data else b""))

    def collect(self, status):
        stop = status["stoppedAtNs"]
        start = status["startedAtNs"]
        if start is None:
            return
        until = stop if stop is not None else time.time_ns()
        for service in SERVICES:
            cursor = status["cursors"].get(service)
            if cursor and cursor.get("until", 0) >= until:
                continue
            try:
                self.collect_service(status["collectionId"], service, cursor, start, until,
                                     limit=status["serviceSegmentBytes"])
            except (subprocess.SubprocessError, OSError, ValueError) as error:
                print(f"Diagnostics collector: {service}: {type(error).__name__}", flush=True)
                cursor = self.control("status")["cursors"].get(service)
                self.control("service", period=status["collectionId"], service=service,
                             previous=cursor, cursor=None, lines="", gap=True)

    def collect_service(self, period, service, previous, start, until, *, limit=SEGMENT_BYTES):
        container = self.compose("ps", "-aq", service).decode().strip()
        if not container:
            raise ValueError("Docker container unavailable")
        current = previous if previous and previous["container"] == container else None
        gap = previous is not None and current is None
        since = max(start, current["ns"] if current else start)
        raw = self.docker("logs", "--timestamps", "--since", docker_time(max(0, since - 1)),
                          "--until", docker_time(until), container, logs=True)
        lines = []
        size = 0
        anchor = current is None or current.get("hash") is None
        last = current if current else {"container": container, "ns": start, "hash": None, "ordinal": 0}
        occurrences = {}
        for line in raw.splitlines(keepends=True):
            try:
                ns = timestamp_ns(line)
            except ValueError:
                gap = True
                continue
            if ns < since or ns >= until:
                continue
            fingerprint = hashlib.sha256(line).hexdigest()
            key = (ns, fingerprint)
            occurrences[key] = ordinal = occurrences.get(key, 0) + 1
            if not anchor and ns == current["ns"] and fingerprint == current["hash"] and ordinal == current["ordinal"]:
                anchor = True
                continue
            if not anchor and ns == current["ns"]:
                continue
            if not anchor:
                gap = True
                anchor = True
            output = redact_caddy(line) if service == "caddy" else line
            output = output.decode(errors="replace").encode()
            if len(output) > limit:
                gap = True
                output = b""
            if lines and size + len(output) > limit:
                self.commit(period, service, previous, last, lines, gap)
                previous = last
                lines, size, gap = [], 0, False
            last = {"container": container, "ns": ns, "hash": fingerprint, "ordinal": ordinal}
            if output:
                lines.append(output)
                size += len(output)
        self.commit(period, service, previous, {**last, "until": until}, lines, gap or not anchor)

    def commit(self, period, service, previous, cursor, lines, gap):
        self.control("service", period=period, service=service, previous=previous, cursor=cursor,
                     lines=b"".join(lines).decode(errors="replace"), gap=gap)


def docker_time(ns):
    return f"{ns // 10**9}.{ns % 10**9:09d}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("on", "off", "status", "poll"))
    args = parser.parse_args()
    collector = Collector(Path(__file__).resolve().parents[2])
    if args.action == "status":
        print(json.dumps(collector.control("status"), indent=2))
    elif args.action == "on":
        status = collector.control("status")
        if not status["enabled"]:
            collector.collect(status)
        print(json.dumps(collector.control("on"), indent=2))
    else:
        status = collector.control("off" if args.action == "off" else "status")
        collector.collect(status)
        if args.action == "off":
            print(json.dumps(collector.control("status"), indent=2))


if __name__ == "__main__":
    main()
