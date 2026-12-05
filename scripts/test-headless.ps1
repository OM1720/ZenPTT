param([switch]$WithDocker, [string]$TestImage = "zenptt-headless-test")

$ErrorActionPreference = "Stop"
$containerPrefix = "zenptt-headless-check-" + [guid]::NewGuid().ToString("N")
$repoRoot = Split-Path -Parent $PSScriptRoot
$output = Join-Path $repoRoot "acceptance/artifacts/headless-check/$containerPrefix"
$lifecycle = Join-Path $PSScriptRoot "test-run.py"
$ownership = Join-Path $output "docker-ownership.json"
$labels = @("--label", "org.zenptt.test.run=$containerPrefix")
$TestImage = "${TestImage}-$($containerPrefix.Substring('zenptt-headless-check-'.Length)):latest"
$python = Join-Path $repoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    $python = Join-Path $repoRoot ".venv/bin/python"
}
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Project virtual environment is missing: $python"
}
if (-not (Get-Command ffmpeg -CommandType Application -ErrorAction SilentlyContinue)) {
    throw "FFmpeg is required on PATH for the offline MP3 tests. Install FFmpeg before running the headless gate."
}

$result = [ordered]@{
    run_id = $containerPrefix; started_at = [DateTime]::UtcNow.ToString("o")
    build_id = $null; checks = @(); primary_error = $null; cleanup_errors = @()
}
$failure = $null
New-Item -ItemType Directory -Path $output | Out-Null
Push-Location $repoRoot
try {
    $head = & git -C $repoRoot rev-parse --verify --quiet HEAD
    if ($LASTEXITCODE -eq 0) { $result.build_id = $head }
    elseif ($LASTEXITCODE -ne 1) { throw "Unable to identify local Git checkout" }
    $previousPythonPath = $env:PYTHONPATH
    $env:PYTHONPATH = Join-Path $repoRoot "headless/src"
    try {
        & $python scripts/run-bounded.py 120 $python -B -m pytest headless/tests examples/qrz_bot/tests `
            -q -p no:cov -p no:cacheprovider --basetemp (Join-Path $output "pytest") 2>&1 |
            Tee-Object -FilePath (Join-Path $output "pytest.log")
        if ($LASTEXITCODE -ne 0) { throw "Headless tests failed" }
        $result.checks += "pytest"
        & $python scripts/run-bounded.py 120 $python -m ruff check `
                headless/src headless/tests examples/qrz_bot `
                scripts/headless-live-proxy.py scripts/headless-test-hooks.py `
                scripts/headless-tail-handler.py scripts/test-headless-live.py `
                scripts/test-headless-boundaries.py `
                scripts/test-headless-contract.py `
                scripts/test-headless-audio.py `
                scripts/test-headless-signal.py scripts/run-bounded.py
        if ($LASTEXITCODE -ne 0) { throw "Headless Ruff failed" }
        & (Join-Path $PSScriptRoot "test-headless-live.ps1") -CheckMetadataOnly
        $result.checks += @("ruff", "metadata")
    } finally {
        $env:PYTHONPATH = $previousPythonPath
    }
    if ($WithDocker) {
        & $python $lifecycle prepare-named $ownership $containerPrefix $TestImage
        if ($LASTEXITCODE -ne 0) { throw "Headless Docker ownership check failed" }
        $builder = & $python $lifecycle select-builder $ownership
        if ($LASTEXITCODE) { throw "Cannot reserve Headless build worker" }
        & $python scripts/run-bounded.py 600 docker buildx build --builder $builder --load --pull=false `
            --tag $TestImage @labels ./headless
        if ($LASTEXITCODE -ne 0) { throw "Headless container build failed" }
        & $python scripts/run-bounded.py 120 docker run --rm @labels --name "${containerPrefix}-audio" `
                -v "${repoRoot}/scripts/test-headless-audio.py:/test-audio.py:ro" `
                -v "${repoRoot}/scripts/test-headless-live.py:/test.py:ro" `
                -v "${repoRoot}/examples/qrz_bot/assets/QRZ.pcm:/audio/QRZ.pcm:ro" `
                $TestImage python /test-audio.py
        if ($LASTEXITCODE -ne 0) { throw "Headless container codec test failed" }
        & $python scripts/run-bounded.py 120 docker run --rm @labels --name "${containerPrefix}-signal" `
            -v "${repoRoot}/scripts/test-headless-signal.py:/test-signal.py:ro" `
            -v "${repoRoot}/examples/qrz_bot/qrz_bot.py:/example/qrz_bot.py:ro" `
            -e PYTHONPATH=/example:/app/src `
            $TestImage python /test-signal.py
        if ($LASTEXITCODE -ne 0) { throw "Headless Linux shutdown test failed" }
        & $python scripts/run-bounded.py 120 docker run --rm @labels --name "${containerPrefix}-isolation" `
                $TestImage python -c `
                "import importlib.util,pathlib; assert importlib.util.find_spec('zenptt_headless.qrz_bot') is None; assert not pathlib.Path('/audio/QRZ.pcm').exists()"
        if ($LASTEXITCODE -ne 0) { throw "Production headless image contains QRZ example files" }
        $result.checks += @("docker-build", "native-codec", "shutdown-signal", "image-isolation")
    }
} catch {
    $failure = $_
    $result.primary_error = $_.Exception.ToString()
} finally {
    try {
        if (Test-Path -LiteralPath $ownership) {
            $message = & $python $lifecycle cleanup $ownership 2>&1
            if ($LASTEXITCODE -ne 0) { $result.cleanup_errors += ($message -join "`n") }
        }
        if (-not $failure -and -not $result.cleanup_errors.Count) {
            & $python $lifecycle prune $output
            if ($LASTEXITCODE -ne 0) { $result.cleanup_errors += "Headless working files could not be removed" }
        }
        $result.status = if ($failure -or $result.cleanup_errors.Count) { "failed" } else { "passed" }
        $result.cleanup_status = if ($result.cleanup_errors.Count) { "failed" } else { "complete" }
        $result.finished_at = [DateTime]::UtcNow.ToString("o")
        $temporary = Join-Path $output ".result.tmp"
        $result | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $temporary
        [IO.File]::Move($temporary, (Join-Path $output "result.json"), $true)
    } finally { Pop-Location }
}

if ($failure) { throw $failure }
if ($result.cleanup_errors.Count) { throw "Headless cleanup failed. See $output" }
Write-Output "Headless test gate passed"
