"""Controlled responses only: these fixtures do not contact any deployment."""

import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

SPEC = importlib.util.spec_from_file_location(
    "probes", Path(__file__).parents[2] / "scripts/deployment-probes.py")
PROBES = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PROBES)
TARGET_SPEC = importlib.util.spec_from_file_location(
    "target_inspection", Path(__file__).parents[2] / "scripts/inspect-deployment.py")
TARGET = importlib.util.module_from_spec(TARGET_SPEC)
TARGET_SPEC.loader.exec_module(TARGET)
WORKER_SPEC = importlib.util.spec_from_file_location(
    "deployment_worker", Path(__file__).parents[2] / "scripts/check-deployment.py")
WORKER = importlib.util.module_from_spec(WORKER_SPEC)
WORKER_SPEC.loader.exec_module(WORKER)


class DeploymentFixtures(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.package = Path(temporary.name)
        self.apk = b"fixture APK"
        self.release = dict(version_code=1, version_name="fixture", size_bytes=len(self.apk),
                            sha256=hashlib.sha256(self.apk).hexdigest())
        with zipfile.ZipFile(self.package / "zenptt-server.zip", "w") as archive:
            archive.writestr("server/releases/release.json", json.dumps(self.release))
            archive.writestr("web/dist/index.html", b"fixture web")
        self.profile = {"base_url": "https://fixture.invalid"}
        self.calls = []

    def fetch(self, base, path, limit, headers=None):
        self.calls.append(path)
        if path == "/health":
            return 200, {}, b'{"status":"ok"}'
        if path == "/app/latest":
            return 200, {}, json.dumps(self.release).encode()
        if path.endswith("/download"):
            if headers:
                self.assertEqual(headers, {"Range": "bytes=0-0"})
                return 206, {"Content-Range": f"bytes 0-0/{len(self.apk)}"}, self.apk[:1]
            return 200, {}, self.apk
        return 200, {}, b"fixture web"

    def test_required_routes_and_wss(self):
        wss_calls = []
        result = PROBES.verify(self.profile, self.package, self.fetch, wss_calls.append)
        self.assertTrue(all(result.values()))
        self.assertEqual(wss_calls, ["https://fixture.invalid"])
        self.assertIn("/web/", self.calls)
        self.assertIn("/", self.calls)

    def test_different_download_is_rejected(self):
        def wrong(base, path, limit, headers=None):
            status, values, body = self.fetch(base, path, limit, headers)
            return status, values, b"bad" if path.endswith("/download") else body
        with self.assertRaisesRegex(ValueError, "APK differs"):
            PROBES.verify(self.profile, self.package, wrong, lambda _: None)

    def test_ignored_range_is_rejected(self):
        def wrong(base, path, limit, headers=None):
            return self.fetch(base, path, limit, None)
        with self.assertRaisesRegex(ValueError, "range"):
            PROBES.verify(self.profile, self.package, wrong, lambda _: None)

    def test_web_bytes_are_checked(self):
        def wrong(base, path, limit, headers=None):
            if path == "/":
                return 200, {}, b"stale"
            return self.fetch(base, path, limit, headers)
        with self.assertRaisesRegex(ValueError, "web content"):
            PROBES.verify(self.profile, self.package, wrong, lambda _: None)

    def test_untrusted_origin_scheme_is_rejected_before_network(self):
        with self.assertRaisesRegex(ValueError, "HTTPS origin"):
            PROBES.verify({"base_url": "http://fixture.invalid"}, self.package,
                          lambda *args: self.fail("Network invoked"), lambda _: None)

    def test_wss_requires_protocol_status_and_accept(self):
        key = base64.b64encode(b"0123456789abcdef").decode()
        self.assertIn(b"Sec-WebSocket-Protocol: zenptt.v5", PROBES.websocket_headers("fixture", key))
        accept = base64.b64encode(hashlib.sha1((key + PROBES.GUID).encode()).digest()).decode()
        response = ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\nSec-WebSocket-Protocol: zenptt.v5\r\n\r\n").encode()
        PROBES.validate_websocket(response, key)
        with self.assertRaises(ValueError):
            PROBES.validate_websocket(response.replace(b"zenptt.v5", b"zenptt.v4"), key)
        with self.assertRaises(ValueError):
            PROBES.validate_websocket(response.replace(b"101", b"200"), key)
        with self.assertRaises(ValueError):
            PROBES.validate_websocket(response, "another-key")


class TargetFixtures(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        runtime = self.root / "runtime"
        runtime.mkdir()
        self.sources = {"server/app/main.py": b"fixture server", "headless/src/echo.py": b"fixture echo",
                        "web/dist/index.html": b"fixture web", "Caddyfile": b"fixture ingress",
                        "compose.yaml": (Path(__file__).resolve().parents[2] / "compose.yaml").read_bytes()}
        with zipfile.ZipFile(self.root / "zenptt-server.zip", "w") as archive:
            for name, body in self.sources.items():
                archive.writestr(name, body)
                target = runtime / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(body)
        for name in ("server.env", "install-update.sh", "zenptt.apk"):
            (self.root / name).write_text("fixture")
        (runtime / "server.env").write_text("fixture config")
        (runtime / "server.env").chmod(0o600)
        (runtime / "server/releases").mkdir()
        (runtime / "server/releases/zenptt-1.apk").write_text("fixture")
        (self.root / "operation.log").write_text("fixture operation")
        self.candidate = {"files": {name: TARGET.sha(self.root / name) for name in
                                   ("server.env", "install-update.sh", "zenptt.apk", "zenptt-server.zip")},
                          "release": {"version_code": 1}}
        self.profile = {"target": "fixture", "install_directory": str(self.root), "compose_project": "fixture",
                        "runtime_overrides": {"server.env": TARGET.sha(runtime / "server.env")},
                        "preservation_baseline_sha256": "b" * 64,
                        "ports": {name: {} for name in ("caddy", "zenptt-server", "echo-supervisor")},
                        "launch": {name: {"fixture": "launch"} for name in ("zenptt-server", "echo-supervisor")}}
        import re
        self.image_ref = re.search(r"image: (caddy:[^\s]+)", self.sources["compose.yaml"].decode())[1]
        self.profile["caddy_image"] = {"reference": self.image_ref, "image_id": "sha256:" + "c" * 64}
        self.profile["launch"]["caddy"] = {
            "sha256": hashlib.sha256(b"qualified upstream executable").hexdigest(),
            "executable": "/usr/bin/caddy", "cwd": "/srv", "uid": 0, "umask": "0022",
            "PATH": "/usr/bin", "argv": ["caddy", "run"]}
        self.profile["configuration_sha256"] = TARGET.canonical_sha(self.profile["runtime_overrides"])
        self.receipts = []
        for kind in ("installer", "preservation"):
            self.receipts.append({"kind": kind, "candidate_sha256": TARGET.canonical_sha(self.candidate),
                                  "profile_sha256": TARGET.canonical_sha(self.profile), "status": "passed", "exit_code": 0,
                                  "execution_complete": True, "job_id": "fixture", "log_path": str(self.root / "operation.log"),
                                  "log_sha256": TARGET.sha(self.root / "operation.log"), "baseline_sha256": "b" * 64})

    def run_command(self, *args):
        if args[:2] == ("docker", "ps"):
            return "caddy server echo"
        if args[:3] == ("docker", "image", "inspect"):
            return json.dumps([{"Id": self.profile["caddy_image"]["image_id"], "RepoDigests": [self.image_ref]}])
        if args[:2] == ("docker", "inspect"):
            return json.dumps([{"Id": name, "Image": self.profile["caddy_image"]["image_id"], "Config": {"Image": self.image_ref, "Labels": {"com.docker.compose.service": name}},
                                "State": {"Running": True, "Health": {"Status": "healthy"}},
                                "HostConfig": {"PortBindings": {}}, "Mounts": [
                                    {"Destination": "/etc/caddy/Caddyfile", "Source": str(self.root / "runtime/Caddyfile"), "RW": False},
                                    {"Destination": "/srv/web", "Source": str(self.root / "runtime/web/dist"), "RW": False}]}
                               for name in ("caddy", "zenptt-server", "echo-supervisor")])
        if args[0] == "ss":
            return ""
        if args[:2] == ("docker", "exec"):
            if args[2] == "caddy":
                launch = self.profile["launch"]["caddy"]
                return "\0".join([launch[name] for name in ("sha256", "executable", "cwd")]
                                  + [str(launch["uid"]), launch["umask"], launch["PATH"]]
                                  + launch["argv"] + [""])
            compile(args[-2], "container-probe", "exec")
            return json.dumps({"files": json.loads(args[-1]), "launch": {"fixture": "launch"}})
        self.fail("Unexpected target command")

    def test_running_caddy_image_and_digest_mismatch_is_rejected(self):
        def changed(*args):
            result = self.run_command(*args)
            if args[:2] == ("docker", "inspect"):
                rows = json.loads(result)
                rows[0]["Image"] = "sha256:" + "d" * 64
                return json.dumps(rows)
            return result
        with self.assertRaisesRegex(ValueError, "Running Caddy image"):
            TARGET.verify(self.profile, self.candidate, *self.receipts, run=changed)

    def test_unresolved_caddy_digest_is_rejected(self):
        def changed(*args):
            if args[:3] == ("docker", "image", "inspect"):
                return json.dumps([{"Id": self.profile["caddy_image"]["image_id"], "RepoDigests": []}])
            return self.run_command(*args)
        with self.assertRaisesRegex(ValueError, "digest is not locally resolved"):
            TARGET.verify(self.profile, self.candidate, *self.receipts, run=changed)

    def test_target_identity_and_receipts(self):
        result = TARGET.verify(self.profile, self.candidate, *self.receipts, run=self.run_command)
        self.assertTrue(result["runtime_identity"])
        self.assertTrue(result["preservation"])

    def test_frozen_target_caddy_override_checks_bytes_mount_and_boundary(self):
        override = self.root / "target.Caddyfile"
        override.write_text("fixture target TLS")
        self.profile["caddy_configuration"] = {"path": override.name, "sha256": TARGET.sha(override)}

        def bind_receipts():
            for receipt in self.receipts:
                receipt["profile_sha256"] = TARGET.canonical_sha(self.profile)

        def inspect_target(*args):
            result = self.run_command(*args)
            if args[:2] == ("docker", "inspect"):
                rows = json.loads(result)
                for row in rows:
                    row["Mounts"][0]["Source"] = str(override)
                return json.dumps(rows)
            return result

        bind_receipts()
        self.assertTrue(TARGET.verify(self.profile, self.candidate, *self.receipts, run=inspect_target)["runtime_identity"])
        with self.assertRaisesRegex(ValueError, "mount differs"):
            TARGET.verify(self.profile, self.candidate, *self.receipts, run=self.run_command)
        override.write_text("changed")
        with self.assertRaisesRegex(ValueError, "configuration differs"):
            TARGET.verify(self.profile, self.candidate, *self.receipts, run=inspect_target)
        self.profile["caddy_configuration"]["path"] = "../outside.Caddyfile"
        bind_receipts()
        with self.assertRaisesRegex(ValueError, "escapes"):
            TARGET.verify(self.profile, self.candidate, *self.receipts, run=inspect_target)

    def test_unexpected_port_is_rejected(self):
        def wrong(*args):
            if args[0] == "ss":
                return "LISTEN 8000"
            return self.run_command(*args)
        with self.assertRaisesRegex(ValueError, "8000"):
            TARGET.verify(self.profile, self.candidate, *self.receipts, run=wrong)

    def test_running_image_source_mismatch_is_rejected(self):
        def wrong(*args):
            if args[:2] == ("docker", "exec"):
                return json.dumps({"files": {}, "launch": {"fixture": "launch"}})
            return self.run_command(*args)
        with self.assertRaisesRegex(ValueError, "Running source"):
            TARGET.verify(self.profile, self.candidate, *self.receipts, run=wrong)

    def test_running_caddy_binary_mismatch_is_rejected(self):
        def wrong(*args):
            if args[:3] == ("docker", "exec", "caddy"):
                return self.run_command(*args).replace(self.profile["launch"]["caddy"]["sha256"], "0" * 64)
            return self.run_command(*args)
        with self.assertRaisesRegex(ValueError, "Running Caddy binary"):
            TARGET.verify(self.profile, self.candidate, *self.receipts, run=wrong)

    def test_incomplete_installer_receipt_is_rejected_before_commands(self):
        self.receipts[0]["execution_complete"] = False
        with self.assertRaisesRegex(ValueError, "receipt"):
            TARGET.verify(self.profile, self.candidate, *self.receipts, run=lambda *args: self.fail("Command invoked"))


class WorkerFixtures(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        (self.root / "scripts").mkdir()
        for name in ("check-deployment.py", "inspect-deployment.py", "deployment-probes.py"):
            (self.root / "scripts" / name).write_text("frozen fixture method")
        self.artifacts = {}
        for name, value in (("candidate", {"directory": "package"}), ("profile", {"target": "fixture"}),
                            ("installer-receipt", {}), ("preservation-receipt", {}), ("environment", {})):
            path = self.root / (name + ".json")
            path.write_text(json.dumps(value))
            self.artifacts[path.name] = WORKER.digest(path)
        self.manifest = {"sources": {"scripts/check-deployment.py": WORKER.digest(self.root / "scripts/check-deployment.py")},
                         "artifacts": self.artifacts, "local_only": {}, "input_sha256": "a" * 64, "source_sha256": "b" * 64}
        (self.root / "inputs.json").write_text(json.dumps(self.manifest))
        self.argv = ["check-deployment", "--root", str(self.root), "--inputs", str(self.root / "inputs.json"),
                     "--output", str(self.root / "result"), "--job-id", "fixture"]
        for name in ("candidate", "profile", "installer-receipt", "preservation-receipt", "environment"):
            self.argv += ["--" + name, str(self.root / (name + ".json"))]

    def execute(self, failure=False):
        def inspect(*args):
            if failure:
                raise ValueError("primary fixture failure")
            return {"target": "fixture", "runtime_identity": True}
        def modules(name):
            return SimpleNamespace(verify=inspect, canonical_sha=TARGET.canonical_sha) if name == "inspect-deployment" else SimpleNamespace(verify=lambda *args: {"wss_v5": True})
        with patch("sys.argv", self.argv), patch.object(WORKER, "__file__", str(self.root / "scripts/check-deployment.py")), patch.object(WORKER, "module", side_effect=modules):
            return WORKER.main()

    def test_completed_result_retains_observations_and_refuses_reexecution(self):
        self.assertEqual(self.execute(), 0)
        report = json.loads((self.root / "result/result.json").read_text())
        self.assertTrue(report["execution_complete"])
        self.assertEqual(report["observations"]["target.json"], WORKER.digest(self.root / "result/target.json"))
        with self.assertRaisesRegex(ValueError, "already has output"):
            self.execute()

    def test_primary_failure_stays_failed_with_log(self):
        self.assertEqual(self.execute(failure=True), 1)
        report = json.loads((self.root / "result/result.json").read_text())
        self.assertEqual(report["status"], "failed")
        self.assertFalse(report["inputs_verified_after"])
        self.assertIn("primary fixture failure", (self.root / "result/check.log").read_text())

if __name__ == "__main__":
    unittest.main()
