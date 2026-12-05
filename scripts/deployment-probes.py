"""Bounded, read-only HTTPS/WSS probes. Execute on an authorized external observer."""

import argparse
import base64
import hashlib
import json
from pathlib import Path
import socket
import ssl
import urllib.parse
import urllib.request
import zipfile


TIMEOUT = 15
MAX_HEADER = 16384
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def request(base, path, limit, headers=None):
    url = base + path
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=TIMEOUT) as response:
        if response.url != url:
            raise ValueError("Unexpected deployment redirect")
        body = response.read(limit + 1)
        if len(body) > limit:
            raise ValueError("Deployment response exceeds expected size")
        return response.status, dict(response.headers.items()), body


def websocket_headers(host, key):
    return (f"GET /ws HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Protocol: zenptt.v5\r\n\r\n").encode()


def validate_websocket(response, key):
    lines = response.decode("ascii").split("\r\n")
    if len(lines[0].split()) < 2 or lines[0].split()[:2] != ["HTTP/1.1", "101"]:
        raise ValueError("WSS upgrade did not return HTTP 101")
    headers = {}
    for line in lines[1:]:
        if not line:
            break
        name, value = line.split(":", 1)
        name = name.lower()
        if name in headers:
            raise ValueError("Duplicate WSS response header")
        headers[name] = value.strip()
    expected = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
    if (headers.get("sec-websocket-protocol") != "zenptt.v5"
            or headers.get("sec-websocket-accept") != expected
            or headers.get("upgrade", "").lower() != "websocket"
            or "upgrade" not in [v.strip().lower() for v in headers.get("connection", "").split(",")]):
        raise ValueError("Invalid WSS protocol, upgrade or accept hash")


def websocket(base):
    parsed = urllib.parse.urlsplit(base)
    key = base64.b64encode(__import__("os").urandom(16)).decode()
    context = ssl.create_default_context()
    with socket.create_connection((parsed.hostname, parsed.port or 443), timeout=TIMEOUT) as tcp:
        with context.wrap_socket(tcp, server_hostname=parsed.hostname) as tls:
            tls.sendall(websocket_headers(parsed.netloc, key))
            response = b""
            # A global job deadline is also mandatory in the external adapter.
            while b"\r\n\r\n" not in response and len(response) < MAX_HEADER:
                chunk = tls.recv(min(4096, MAX_HEADER - len(response)))
                if not chunk:
                    raise ValueError("WSS closed before the handshake completed")
                response += chunk
            if b"\r\n\r\n" not in response:
                raise ValueError("WSS response headers exceed the limit")
            validate_websocket(response.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n", key)


def verify(profile, package, fetch=request, wss=websocket):
    base = profile["base_url"].rstrip("/")
    parsed = urllib.parse.urlsplit(base)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.path
            or parsed.query or parsed.fragment or parsed.username or parsed.password):
        raise ValueError("An HTTPS origin with trusted TLS is required")
    with zipfile.ZipFile(package / "zenptt-server.zip") as archive:
        release = json.loads(archive.read("server/releases/release.json"))
        status, _, body = fetch(base, "/health", 1024)
        if status != 200 or json.loads(body) != {"status": "ok"}:
            raise ValueError("Health response differs")
        status, _, body = fetch(base, "/app/latest", 16384)
        actual = json.loads(body)
        if status != 200 or any(actual.get(k) != release[k] for k in ("version_code", "version_name", "sha256", "size_bytes")):
            raise ValueError("Release metadata differs")
        path = f"/app/releases/{release['version_code']}/download"
        status, _, body = fetch(base, path, release["size_bytes"])
        if status != 200 or len(body) != release["size_bytes"] or hashlib.sha256(body).hexdigest() != release["sha256"]:
            raise ValueError("Downloaded APK differs")
        status, headers, sample = fetch(base, path, 1, {"Range": "bytes=0-0"})
        headers = {k.lower(): v for k, v in headers.items()}
        if status != 206 or sample != body[:1] or headers.get("content-range") != f"bytes 0-0/{len(body)}":
            raise ValueError("APK range response differs")
        entries = [name for name in archive.namelist() if name.startswith("web/dist/") and not name.endswith("/")]
        if not entries or len(entries) > 500:
            raise ValueError("Invalid web inventory")
        for name in entries:
            relative = name.removeprefix("web/dist/")
            if ".." in relative.split("/") or "\\" in relative:
                raise ValueError("Invalid web path")
            paths = ["/web/" + urllib.parse.quote(relative)]
            if relative == "index.html":
                paths += ["/", "/web/"]
            expected = archive.read(name)
            for web_path in paths:
                status, _, body = fetch(base, web_path, len(expected))
                if status != 200 or body != expected:
                    raise ValueError("Hosted web content differs: " + web_path)
    wss(base)
    return {name: True for name in ("trusted_https", "health", "release", "apk_hash", "apk_range", "web_content", "wss_v5")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--output", type=Path, help="Write a new report file (defaults to stdout)")
    args = parser.parse_args()
    result = verify(json.loads(args.profile.read_text(encoding="utf-8-sig")), args.package)
    if args.output:
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(result, output, indent=2)
    else:
        print(json.dumps(result))


if __name__ == "__main__":
    main()
