"""Controlled ADB contract checks; no process, network or wall-clock measurement."""

import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "snapshot", Path(__file__).parents[2] / "scripts" / "save-android-diagnostics.py"
)
snapshot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(snapshot)


class SnapshotTests(unittest.TestCase):
    def scenario(self, *, pids=("42", "42"), available=True, job="job", build="build", passed=True):
        processes = iter(pids)
        calls = []
        queue = {"enabled": True, "sessionId": "session", "events": [{"seq": 1}]}

        def run(command, **kwargs):
            calls.append(command)
            self.assertEqual(command[:3], ["adb", "-s", "emulator-test"])
            self.assertEqual(kwargs["timeout"], 30)
            args = command[3:]
            if args == ["shell", "pidof", "app.zenptt"]:
                pid = next(processes)
                return subprocess.CompletedProcess(command, 0 if pid else 1, pid, "")
            if args[:3] == ["shell", "am", "instrument"]:
                self.assertIn("--no-restart", args)
                self.assertIn("app.zenptt.DiagnosticsSnapshotTest#saveCurrentQueue", args)
                return subprocess.CompletedProcess(command, 0, "OK (1 test)" if passed else "FAILURES!!!", "")
            self.assertEqual(args, ["shell", "run-as", "app.zenptt", "cat", "files/diagnostics-snapshot.json"])
            return subprocess.CompletedProcess(command, 0, json.dumps({
                "jobId": job, "buildId": build, "available": available,
                "snapshot": queue if available else None,
            }), "")

        with tempfile.TemporaryDirectory() as directory, patch.object(snapshot.subprocess, "run", run):
            output = Path(directory) / "snapshot.json"
            if pids == ("42", "43") or job != "job" or build != "build" or not passed:
                with self.assertRaises(RuntimeError):
                    snapshot.save_snapshot("emulator-test", "job", "build", output)
                self.assertFalse(output.exists())
            else:
                result = snapshot.save_snapshot("emulator-test", "job", "build", output)
                self.assertEqual(json.loads(output.read_text()), result)
                if pids[0]:
                    self.assertEqual(result["snapshot"], queue if available else None)
                else:
                    self.assertFalse(result["available"])
                    self.assertEqual(len(calls), 1)
                with self.assertRaises(ValueError):
                    snapshot.save_snapshot("emulator-test", "job", "build", output)

    def test_preserves_running_queue(self):
        self.scenario()

    def test_absent_process_never_starts_instrumentation(self):
        self.scenario(pids=("",))

    def test_absent_service_is_explicit(self):
        self.scenario(available=False)

    def test_restarted_process_is_rejected(self):
        self.scenario(pids=("42", "43"))

    def test_stale_job_is_rejected(self):
        self.scenario(job="old")

    def test_stale_build_is_rejected(self):
        self.scenario(build="old")

    def test_failed_instrumentation_is_rejected(self):
        self.scenario(passed=False)


class ExistingRpcSnapshotTests(unittest.TestCase):
    def scenario(self,fault=None):
        calls=[];requests=[];created=False
        body={'jobId':'job','buildId':'build','available':True,'snapshot':{'enabled':True,'sessionId':'session','events':[{'seq':7}]}}
        def request():
            nonlocal created
            requests.append('same-native-saveDiagnosticQueue')
            if fault=='callback':raise RuntimeError('Controlled RPC failure')
            created=True
        def run(argv,**kwargs):
            nonlocal created
            calls.append(argv[3:]);self.assertEqual(argv[:3],['adb','-s','emulator-test']);self.assertEqual(kwargs['timeout'],30)
            if argv[3:]==['shell','pidof','app.zenptt']:
                if fault=='absent':return subprocess.CompletedProcess(argv,1,'','')
                return subprocess.CompletedProcess(argv,0,'43' if fault=='pid' and created else '42','')
            self.assertTrue(created);self.assertEqual(argv[3:],['shell','run-as','app.zenptt','cat','files/diagnostics-snapshot.json'])
            value=dict(body)
            if fault=='job':value['jobId']='old'
            elif fault=='build':value['buildId']='old'
            return subprocess.CompletedProcess(argv,0,json.dumps(value),'')
        with tempfile.TemporaryDirectory() as folder,patch.object(snapshot.subprocess,'run',run):
            output=Path(folder)/'snapshot.json'
            if fault in ('callback','pid','job','build'):
                with self.assertRaises(RuntimeError):snapshot.save_snapshot('emulator-test','job','build',output,request_snapshot=request)
                self.assertFalse(output.exists())
            else:
                result=snapshot.save_snapshot('emulator-test','job','build',output,request_snapshot=request)
                self.assertEqual(result,body if fault is None else {'jobId':'job','buildId':'build','available':False,'snapshot':None})
            self.assertEqual(len(requests),0 if fault=='absent' else 1)
            self.assertFalse(any('instrument' in row for row in calls))
            self.assertFalse(any('force-stop' in row for row in calls))
    def test_existing_rpc_keeps_canonical_pid_identity_and_queue_guards(self):self.scenario()
    def test_absent_process_does_not_call_rpc_or_start_service(self):self.scenario('absent')
    def test_rpc_failure_has_no_instrumentation_fallback(self):self.scenario('callback')
    def test_changed_process_is_not_relabelled_as_same_queue(self):self.scenario('pid')
    def test_old_job_or_build_is_rejected(self):
        for fault in ('job','build'):
            with self.subTest(fault=fault):self.scenario(fault)



if __name__ == "__main__":
    unittest.main()
