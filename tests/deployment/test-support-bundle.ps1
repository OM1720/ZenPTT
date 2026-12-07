param([string]$ProjectName)

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "../..")).Path
$python = Join-Path $repoRoot ".venv/Scripts/python.exe"
if (-not (Test-Path -LiteralPath $python)) { $python = Join-Path $repoRoot ".venv/bin/python" }
$archive = Join-Path ([IO.Path]::GetTempPath()) ("zenptt-support-" + [guid]::NewGuid() + ".tar.gz")
$compose = @("docker", "compose")
if ($ProjectName) { $compose += @("-p", $ProjectName) }
$compose += @("--env-file", "server.local.env")

$check = @'
import json
import subprocess
import sys
import tarfile
from pathlib import Path

path, *command = sys.argv[1:]
sys.path.insert(0, str(Path.cwd() / "server"))
from app.diagnostic_collect import Collector

collector = Collector(Path.cwd(), command[2:])
status = collector.control("status")
assert not status["enabled"], status
collector.collect(status)
with open(path, "wb") as stream:
    subprocess.run([*command, "exec", "-T", "zenptt-server", "python", "-m", "app.diagnostic_export"],
                   stdout=stream, check=True, timeout=60)
with tarfile.open(path) as archive:
    entries = archive.getnames()
    assert {"summary.txt", "diagnostics", "services"} <= set(entries)
    reports = [name for name in entries if name.startswith("diagnostics/")]
    assert reports
    assert any(name.startswith("services/caddy-") for name in entries)
    assert any(name.startswith("services/zenptt-server-") for name in entries)
    assert all(name.endswith(".json") for name in reports)
    for name in reports:
        record = json.load(archive.extractfile(name))
        assert name == f"diagnostics/{record['report_id']}.json"
    status = json.load(archive.extractfile("summary.txt"))
    assert status["complete"], status
    assert status["usedBytes"] <= status["maxBytes"]
    assert all(name.startswith(("diagnostics/", "services/"))
               for name in set(entries) - {"summary.txt", "diagnostics", "services"})
'@

try {
    & $python -c $check $archive @compose
    if ($LASTEXITCODE -ne 0) { throw "Support bundle validation failed" }
    Write-Output "Support bundle collection passed"
} finally {
    if (Test-Path -LiteralPath $archive) { Remove-Item -LiteralPath $archive -Force }
}
