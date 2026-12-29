"""Controlled selection, content identity and admission regressions; no live services."""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).parents[2]
SPEC = importlib.util.spec_from_file_location("pipeline", ROOT / "scripts/delivery-pipeline.py")
P = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(P)


class SelectionFixtures(unittest.TestCase):
    def test_caddy_image_requires_a_digest_and_refuses_custom_build(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "compose.yaml"
            original = (ROOT / "compose.yaml").read_text()
            path.write_text(original)
            image = P.caddy_image(path)
            for changed in (original.replace(image, "caddy:latest"),
                            original.replace("  caddy:\n", "  caddy:\n    build: ./caddy\n")):
                path.write_text(changed)
                with self.assertRaises(ValueError):
                    P.caddy_image(path)


class CommandFixtures(unittest.TestCase):
    def test_web_build_evidence_requires_success_and_unchanged_outputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            for directory in ("scripts", "private", "web"):
                (root / directory).mkdir()
            (root / ".gitignore").write_text("private/\nweb/dist/\nweb/src/generated/\n__pycache__/\n")
            (root / "web/package-lock.json").write_text("{}")
            for name in ("build-web.ps1", "build-inputs.py"):
                shutil.copyfile(ROOT / "scripts" / name, root / "scripts" / name)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            harness = root / "private/build.ps1"
            harness.write_text('''param([switch]$Fail, [switch]$CleanupFail)
$ErrorActionPreference="Stop"
function docker {
    $global:LASTEXITCODE=0
    if ($args[0] -eq "build" -and $Fail) { $global:LASTEXITCODE=7; return }
    if ($args[0] -eq "rm" -and $CleanupFail) { $global:LASTEXITCODE=7; return }
    if ($args[0] -eq "create") { "fixture-container" }
    if ($args[0] -eq "cp") { Set-Content (Join-Path $args[-1] "fixture.txt") "fixture output" }
}
$name = if ($Fail) { "failed" } elseif ($CleanupFail) { "cleanupfailed" } else { "passed" }
& (Join-Path $PSScriptRoot "../scripts/build-web.ps1") -EvidenceDirectory (Join-Path $PSScriptRoot $name)
''')
            result = subprocess.run(["pwsh", "-NoProfile", "-File", str(harness)], cwd=root, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            evidence = root / "private/passed"
            source_hash = P.sha(P.EVIDENCE.source_files(root))
            P.EVIDENCE.verify_local(root, evidence, "web-build", source_hash)
            (root / "web/dist/fixture.txt").write_text("changed")
            with self.assertRaisesRegex(ValueError, "Invalid local check evidence"):
                P.EVIDENCE.verify_local(root, evidence, "web-build", source_hash)
            failed = subprocess.run(["pwsh", "-NoProfile", "-File", str(harness), "-Fail"], cwd=root, capture_output=True, text=True)
            self.assertNotEqual(failed.returncode, 0)
            self.assertFalse((root / "private/failed/result.json").exists())
            self.assertTrue((root / "private/failed/check.log").exists())
            failed = subprocess.run(["pwsh", "-NoProfile", "-File", str(harness), "-CleanupFail"], cwd=root, capture_output=True, text=True)
            self.assertNotEqual(failed.returncode, 0)
            self.assertFalse((root / "private/cleanupfailed/result.json").exists())
            self.assertIn("cleanup failed", failed.stderr)

    def test_builder_rejects_obsolete_bypass_before_building(self):
        for obsolete, message in ((["-SkipChecks"], "SkipChecks was removed"),
                                  (["-CaddyBuildEvidence", "missing-caddy-fixture"], "CaddyBuildEvidence was removed"),
                                  (["-CaddyBuildEvidence", ""], "CaddyBuildEvidence was removed")):
            with self.subTest(obsolete=obsolete):
                result = subprocess.run(["pwsh", "-NoProfile", "-File", str(ROOT / "scripts/build-hosting-package.ps1"),
                                         "-ExistingAndroidApkManifest", "missing-fixture.json", *obsolete],
                                        capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)

    def test_candidate_builder_is_local_reuses_apk_and_preserves_old_delivery(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            (root / "scripts").mkdir()
            for name in ("build-hosting-package.ps1", "build-inputs.py", "delivery-pipeline.py"):
                shutil.copyfile(ROOT / "scripts" / name, root / "scripts" / name)
            contents = {
                ".gitignore": "private/\ndist/\n.cache/\nserver.env\nserver/releases/\n*.apk\nweb/dist/\n__pycache__/\n",
                "private/secrets/server.env": "ZENPTT_DOMAIN=fixture.invalid\n",
                "compose.yaml": (ROOT / "compose.yaml").read_text(), "Caddyfile": "fixture",
                "private/stand.env": "ZENPTT_DOMAIN=stand.invalid\n",
                "index.html": "fixture", "scripts/install-update.sh": "#!/bin/sh\nexit 0\n",
                "scripts/collect-logs.sh": "#!/bin/sh\nexit 0\n",
                "server/Dockerfile": "fixture", "server/pyproject.toml": "fixture", "server/requirements.lock": "fixture",
                "server/app/main.py": "fixture", "headless/Dockerfile": "fixture", "headless/pyproject.toml": "fixture",
                "headless/requirements.lock": "fixture", "headless/src/zenptt_headless/echo_supervisor.py": "fixture",
                "android/app/src/main/assets/THIRD_PARTY_NOTICES.txt": "fixture",
                "scripts/build-web.ps1": 'Add-Content (Join-Path $PSScriptRoot "../private/builds.txt") "web"\n$global:LASTEXITCODE=0\n',
                "scripts/test-shell-scripts.ps1": '$global:LASTEXITCODE=0\n',
                "scripts/test-local.ps1": 'throw "A candidate must not run full tests"',
                "scripts/publish-apk.ps1": 'throw "A candidate must not publish APKs"',
                "private/app.apk": "fixture apk", "dist/hosting/retained.txt": "keep old delivery",
            }
            for name in ("index.html", "manifest.webmanifest", "icons/apple-touch-icon.png", "icons/zenptt-192.png",
                         "icons/zenptt-512.png", "licenses/OPUS-LICENSE.txt", "licenses/ICONS-LICENSE.txt",
                         "licenses/THIRD-PARTY-NOTICES.txt", "assets/app.js", "assets/app.css", "assets/app.wasm"):
                contents["web/dist/" + name] = "fixture"
            for name, value in contents.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(value, encoding="utf-8")
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            apk = root / "private/app.apk"
            release = root / "server/releases"
            release.mkdir()
            shutil.copyfile(apk, release / "zenptt-1.apk")
            P.write(release / "release.json", {"version_code": 1, "version_name": "fixture",
                    "sha256": P.EVIDENCE.digest(apk), "size_bytes": apk.stat().st_size})
            apk_inputs = {name: digest for name, digest in P.EVIDENCE.source_files(root).items()
                          if name.startswith("android/")}
            apk_inputs["private/secrets/server.env"] = P.EVIDENCE.digest(root / "private/secrets/server.env")
            P.write(root / "private/apks.json", {
                "inputs": apk_inputs,
                "artifacts": {"application": {"path": "private/app.apk", "sha256": P.EVIDENCE.digest(apk),
                              "size_bytes": apk.stat().st_size, "certificate_sha256": "a" * 64}}})
            sdk = root / "private/sdk/build-tools/35.0.0"
            sdk.mkdir(parents=True)
            signer = sdk / ("apksigner.bat" if os.name == "nt" else "apksigner")
            signer.write_text(("@echo off\necho " if os.name == "nt" else "#!/bin/sh\necho ") + "a" * 64 + "\n")
            signer.chmod(0o755)
            harness = root / "private/build.ps1"
            harness.write_text('''param([switch]$DebugApk, [switch]$OverrideEnv)
$ErrorActionPreference="Stop"
function global:aapt-fixture {
    $global:LASTEXITCODE=0
    if ($args[1] -eq 'xmltree') {
        '    A: android:usesCleartextTraffic(0x010104ec)=(type 0x12)0x0'
    } else {
        "package: name='app.zenptt' versionCode='1' versionName='fixture'"
        if ($DebugApk) { 'application-debuggable' }
    }
}
Set-Alias -Name (Join-Path $env:ANDROID_HOME $(if ($IsWindows) { "build-tools/35.0.0/aapt.exe" } else { "build-tools/35.0.0/aapt" })) -Value aapt-fixture -Scope Global
function docker {
    if (($args -join " ") -notmatch "bash -n") { throw "Unexpected Docker operation" }
    $global:LASTEXITCODE=0
}
$target = @{}
$name = "fixture"
if ($OverrideEnv) {
    $target.TargetEnv = Join-Path $PSScriptRoot "stand.env"
    $name = "override"
}
& (Join-Path $PSScriptRoot "../scripts/build-hosting-package.ps1") @target `
    -ExistingAndroidApkManifest (Join-Path $PSScriptRoot "apks.json") `
    -CandidateDirectory (Join-Path $PSScriptRoot "../dist/candidates/$name")
''')
            command = ["pwsh", "-NoProfile", "-File", str(harness)]
            env = os.environ | {"ANDROID_HOME": str(sdk.parents[1])}
            debug = subprocess.run([*command, "-DebugApk"], cwd=root, env=env, capture_output=True, text=True)
            self.assertNotEqual(debug.returncode, 0)
            self.assertIn("requires a non-debuggable APK", debug.stderr)
            result = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            second = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True)
            self.assertNotEqual(second.returncode, 0)
            self.assertIn("already exists", second.stderr)
            self.assertEqual((root / "private/builds.txt").read_text().splitlines(), ["web"])
            self.assertEqual((root / "dist/hosting/retained.txt").read_text(), "keep old delivery")
            self.assertEqual((root / "dist/candidates/fixture/package/zenptt.apk").read_bytes(), apk.read_bytes())
            built = P.validate_candidate(root, root / "dist/candidates/fixture/candidate.json")
            self.assertEqual(built["target_env"], "private/secrets/server.env")
            self.assertEqual((root / "dist/candidates/fixture/package/server.env").read_bytes(),
                             (root / "private/secrets/server.env").read_bytes())
            self.assertEqual(built["provenance"], "dist/candidates/fixture/android-apks.json")
            overridden = subprocess.run([*command, "-OverrideEnv"], cwd=root, env=env, capture_output=True, text=True)
            self.assertEqual(overridden.returncode, 0, overridden.stdout + overridden.stderr)
            override_record = P.validate_candidate(root, root / "dist/candidates/override/candidate.json")
            self.assertEqual(override_record["target_env"], "private/stand.env")
            self.assertEqual((root / "dist/candidates/override/package/server.env").read_bytes(),
                             (root / "private/stand.env").read_bytes())
            (root / "private/apks.json").unlink()
            self.assertEqual(built, P.validate_candidate(root, root / "dist/candidates/fixture/candidate.json"))
            self.assertEqual(built["kind"], "candidate")
            self.assertNotIn("accepted", built.values())
            (root / "private/secrets/server.env").write_text("ZENPTT_DOMAIN=changed.invalid\n")
            with self.assertRaises(ValueError):
                P.validate_candidate(root, root / "dist/candidates/fixture/candidate.json")


if __name__ == "__main__":
    unittest.main()
