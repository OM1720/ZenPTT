#!/usr/bin/env python3
import argparse
import http.client
import json
import ssl
import urllib.parse
import urllib.request
from uuid import uuid4


def connection_for(parsed: urllib.parse.SplitResult) -> http.client.HTTPConnection:
    host = parsed.hostname
    if host is None:
        raise ValueError("Server URL must contain a host")
    if parsed.scheme == "https":
        return http.client.HTTPSConnection(
            host,
            parsed.port or 443,
            timeout=10,
            context=ssl.create_default_context(),
        )
    if parsed.scheme == "http":
        return http.client.HTTPConnection(host, parsed.port or 80, timeout=10)
    raise ValueError("Server URL must use http or https")


def post_report(
    parsed: urllib.parse.SplitResult,
    payload: bytes,
    *,
    chunked: bool,
    observation: str,
) -> tuple[int, bytes]:
    connection = connection_for(parsed)
    path = (parsed.path.rstrip("/") or "") + "/diagnostics?" + urllib.parse.urlencode({"limit_probe": observation})
    headers = {"Content-Type": "application/json"}
    body = [payload[index : index + 16_384] for index in range(0, len(payload), 16_384)]
    try:
        connection.request(
            "POST",
            path,
            body=body if chunked else payload,
            headers=headers,
            encode_chunked=chunked,
        )
        response = connection.getresponse()
        response_body = response.read()
    finally:
        connection.close()

    return response.status, response_body


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("server_url")
    parser.add_argument("max_body_bytes", type=int)
    parser.add_argument("--probe-id", default=uuid4().hex)
    args = parser.parse_args()

    report = {
        "schemaVersion": 1,
        "createdAtMs": 1,
        "appVersion": "limit-gate",
        "androidVersion": "automated",
        "networkStatus": "Connected",
        "headsetStatus": "Not checked",
        "audioRoute": "Not checked",
        "details": f"limit_gate=\u2713\nrun_id={args.probe_id}",
    }
    encoded = json.dumps(report, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    valid_report = len(encoded) <= args.max_body_bytes
    boundary = (encoded if valid_report else b"0").ljust(args.max_body_bytes, b" ")
    parsed = urllib.parse.urlsplit(args.server_url)

    for chunked in (False, True):
        mode = "chunked" if chunked else "content-length"
        status, body = post_report(parsed, boundary + b" ", chunked=chunked, observation=f"{args.probe_id}-over-{mode}")
        if status != 413 or b"Report is too large" in body:
            raise RuntimeError(f"Caddy did not reject the {mode} report at the byte limit plus one (HTTP {status})")
        status, body = post_report(parsed, boundary, chunked=chunked, observation=f"{args.probe_id}-at-{mode}")
        if status != (201 if valid_report else 422) or (valid_report and not json.loads(body).get("report_id")):
            raise RuntimeError(f"The {mode} report at the inclusive byte limit was not accepted (HTTP {status})")

    health_url = args.server_url.rstrip("/") + "/health"
    with urllib.request.urlopen(health_url, timeout=5) as response:
        health = json.load(response)
    if health != {"status": "ok"}:
        raise RuntimeError("Server health check failed after oversized requests")
    print("Caddy rejected content-length and chunked oversized diagnostics with HTTP 413")


if __name__ == "__main__":
    main()
