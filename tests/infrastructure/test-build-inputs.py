"""Controls for Android build provenance."""

import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch


MODULE_PATH = Path(__file__).parents[2] / "scripts" / "build-inputs.py"
SPEC = importlib.util.spec_from_file_location("build_inputs", MODULE_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class ApkProvenanceFixtures(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        names = ["android/app/src/main/App.kt", "android/app/src/androidTest/Device.kt",
                 "android/app/src/test/Unit.kt", "android/headset/src/test/Unit.kt",
                 "android/app/build.gradle.kts", "android/signing.properties"]
        for name in names:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("original")
        apk = self.root / "app.apk"
        apk.write_bytes(b"exact apk")
        self.manifest = self.root / "provenance.json"
        self.manifest.write_text(json.dumps({
            "inputs": {name: MODULE.digest(self.root / name) for name in names},
            "artifacts": {"application": {"path": "app.apk", "sha256": MODULE.digest(apk),
                                           "size_bytes": apk.stat().st_size}},
        }))
        inventory = patch.object(MODULE, "source_files", side_effect=lambda root: {
            path.relative_to(root).as_posix(): MODULE.digest(path)
            for path in (root / "android").rglob("*") if path.is_file()})
        inventory.start()
        self.addCleanup(inventory.stop)

    def test_jvm_only_changes_additions_and_removals_allow_identical_apks(self):
        for module in ("app", "headset"):
            path = self.root / f"android/{module}/src/test/Unit.kt"
            path.write_text("corrected test")
            MODULE.verify_apks(self.root, self.manifest)
            path.unlink()
            MODULE.verify_apks(self.root, self.manifest)
            path.with_name("NewUnit.kt").write_text("new test")
            MODULE.verify_apks(self.root, self.manifest)

    def test_packaged_sources_configuration_and_signing_remain_protected(self):
        for name in ("android/app/src/main/App.kt", "android/app/src/androidTest/Device.kt",
                     "android/app/build.gradle.kts", "android/signing.properties", "app.apk"):
            with self.subTest(name=name):
                path = self.root / name
                original = path.read_bytes()
                path.write_bytes(b"changed")
                with self.assertRaises(ValueError):
                    MODULE.verify_apks(self.root, self.manifest)
                path.write_bytes(original)

    def test_added_instrumentation_source_is_rejected(self):
        (self.root / "android/app/src/androidTest/New.kt").write_text("new")
        with self.assertRaisesRegex(ValueError, "inventory differs"):
            MODULE.verify_apks(self.root, self.manifest)

    def test_test_prefix_cannot_hide_path_traversal(self):
        self.assertFalse(MODULE.jvm_test_source("android/app/src/test/../main/App.kt"))
        self.assertFalse(MODULE.jvm_test_source("android/app/src/test/../../../../outside"))


if __name__ == "__main__":
    unittest.main()
