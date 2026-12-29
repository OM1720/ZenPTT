param(
    [string]$ServerUrl = "http://127.0.0.1:8080",
    [string]$ProjectName,
    [switch]$SyntheticReleaseFixture,
    [switch]$RetainEvidence
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$compose = @("compose")
if ($ProjectName) { $compose += @("-p", $ProjectName) }
$python = Join-Path $repoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python)) { $python = Join-Path $repoRoot ".venv/bin/python" }
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw "Project virtual environment is missing" }
$diagnosticsLimitLine = Get-Content -LiteralPath (Join-Path $repoRoot "server.local.env") |
    Where-Object { $_ -match '^DIAGNOSTICS_MAX_BODY_BYTES=' } |
    Select-Object -First 1
if (-not $diagnosticsLimitLine) { throw "DIAGNOSTICS_MAX_BODY_BYTES is missing" }
$diagnosticsMaxBodyBytes = [int]$diagnosticsLimitLine.Substring(
    $diagnosticsLimitLine.IndexOf('=') + 1
)

if (-not $env:ANDROID_HOME) {
    if ($env:LOCALAPPDATA) {
        $defaultSdk = Join-Path $env:LOCALAPPDATA "Android\Sdk"
        if (Test-Path -LiteralPath $defaultSdk -PathType Container) {
            $env:ANDROID_HOME = $defaultSdk
        }
    }
}
if (-not $SyntheticReleaseFixture -and -not $env:ANDROID_HOME) { throw "ANDROID_HOME is required for APK signature verification" }

$downloadedApk = Join-Path ([System.IO.Path]::GetTempPath()) (
    "zenptt-live-gate-" + [guid]::NewGuid() + ".apk"
)
$limitProbe = [guid]::NewGuid().ToString('N')
$runMarker = "run_id=$limitProbe"
$batch = $null
$failure = $null
$cleanupError = $null
$openedDiagnostics = $false
try {
    $health = Invoke-RestMethod -Uri "$ServerUrl/health"
    if ($health.status -ne "ok") { throw "Server health check failed" }
    & $python (Join-Path $PSScriptRoot "test-idle-websocket.py") $ServerUrl --route-only
    if ($LASTEXITCODE -ne 0) { throw "WebSocket route check failed" }
    & $python (Join-Path $PSScriptRoot "test-idle-websocket.py") $ServerUrl 16
    if ($LASTEXITCODE -ne 0) { throw "Established WebSocket failed beyond the HTTP body deadline" }
    & $python (Join-Path $PSScriptRoot "test-websocket-message-limit.py") $ServerUrl
    if ($LASTEXITCODE -ne 0) { throw "WebSocket message limit check failed" }


    $diagnosticPolicy = Invoke-RestMethod -Uri "$ServerUrl/diagnostics/policy"
    if (-not $diagnosticPolicy.enabled) {
        $diagnosticPolicy = & docker @compose exec -T zenptt-server python -m app.diagnostic_policy on | ConvertFrom-Json
        if ($LASTEXITCODE -ne 0 -or -not $diagnosticPolicy.enabled) { throw "Unable to open diagnostic collection" }
        $openedDiagnostics = $true
    }
    & $python (Join-Path $PSScriptRoot "test-diagnostics-limit.py") $ServerUrl $diagnosticsMaxBodyBytes --probe-id $limitProbe
    if ($LASTEXITCODE -ne 0) { throw "Caddy diagnostics body limit check failed" }
    $access = (& docker @compose logs --no-color zenptt-server) -join "`n"
    if ($LASTEXITCODE -ne 0) { throw "Cannot read the backend access log" }
    foreach ($mode in "content-length", "chunked") {
        if (-not $access.Contains("POST /diagnostics?limit_probe=$limitProbe-at-$mode HTTP/") -or
            $access.Contains("POST /diagnostics?limit_probe=$limitProbe-over-$mode HTTP/")) {
            throw "Backend access log disagrees with the Caddy $mode byte boundary"
        }
    }


    $diagnostic = [ordered]@{
        schemaVersion = 1
        createdAtMs = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
        appVersion = "live-gate"
        androidVersion = "automated"
        networkStatus = "Connected"
        headsetStatus = "Not checked"
        audioRoute = "Not checked"
        details = "channel=none`nlive_gate=true`n$runMarker"
    } | ConvertTo-Json
    $receipt = Invoke-RestMethod `
        -Method Post `
        -Uri "$ServerUrl/diagnostics" `
        -ContentType "application/json" `
        -Body $diagnostic
    if ($receipt.report_id -notmatch '^\d{6}-[0-9A-HJKMNP-TV-Z]{4}$') {
        throw "Server returned an invalid diagnostic code"
    }

    $storedDiagnostic = & docker @compose exec -T zenptt-server `
        cat "/data/diagnostics/$($receipt.report_id).json"
    if ($LASTEXITCODE -ne 0) { throw "Stored diagnostic report was not found" }
    $storedDiagnostic = $storedDiagnostic | ConvertFrom-Json
    if (
        $storedDiagnostic.report_id -ne $receipt.report_id -or
        $storedDiagnostic.report.appVersion -ne "live-gate" -or
        $storedDiagnostic.report.details -ne "channel=none`nlive_gate=true`n$runMarker"
    ) {
        throw "Stored diagnostic report verification failed"
    }

    $batch = Get-Content -LiteralPath (Join-Path $repoRoot "web/fixtures/diagnostics-v2.json") -Raw | ConvertFrom-Json
    $batch.sessionId = [guid]::NewGuid().ToString()
    $batch.batchId = [guid]::NewGuid().ToString()
    $batch | Add-Member -NotePropertyName collectionId -NotePropertyValue $diagnosticPolicy.collectionId
    $batchBody = $batch | ConvertTo-Json -Depth 12 -Compress
    $batchReceipt = Invoke-RestMethod -Method Post -Uri "$ServerUrl/diagnostics" -ContentType "application/json" -Body $batchBody
    if ($batchReceipt.report_id -cne $batch.batchId) { throw "Invalid v2 diagnostic receipt" }
    $beforeRetry = & docker @compose exec -T zenptt-server cat "/data/diagnostics/$($batch.batchId).json"
    if ($LASTEXITCODE -ne 0) { throw "v2 diagnostic report is missing" }
    $retryReceipt = Invoke-RestMethod -Method Post -Uri "$ServerUrl/diagnostics" -ContentType "application/json" -Body $batchBody
    $afterRetry = & docker @compose exec -T zenptt-server cat "/data/diagnostics/$($batch.batchId).json"
    if ($LASTEXITCODE -ne 0 -or $retryReceipt.report_id -cne $batch.batchId -or
        ($beforeRetry -join "`n") -cne ($afterRetry -join "`n")) { throw "v2 retry changed stored diagnostics" }
    ($afterRetry -join "`n") | & $python -c `
        'import json,sys; saved=json.load(sys.stdin); expected=json.load(open(sys.argv[1])); expected.update(sessionId=sys.argv[2],batchId=sys.argv[3],collectionId=sys.argv[4]); assert saved["report"]==expected' `
        (Join-Path $repoRoot "web/fixtures/diagnostics-v2.json") $batch.sessionId $batch.batchId $batch.collectionId
    if ($LASTEXITCODE -ne 0) { throw "Stored v2 diagnostic content differs" }
    & docker @compose exec -T zenptt-server python -c `
        'import json,pathlib,sys; reports=[json.loads(p.read_text()) for p in pathlib.Path("/data/diagnostics").glob("*.json")]; assert sum(r["report"].get("batchId")==sys.argv[1] for r in reports)==1' $batch.batchId
    if ($LASTEXITCODE -ne 0) { throw "v2 retry created duplicate diagnostics" }

    $release = Invoke-RestMethod -Uri "$ServerUrl/app/latest"
    if ($release.version_code -lt 1 -or $release.size_bytes -lt 1) {
        throw "Server returned invalid APK metadata"
    }
    Invoke-WebRequest -Uri "$ServerUrl/app/download" -OutFile $downloadedApk
    $apk = Get-Item -LiteralPath $downloadedApk
    $sha256 = (Get-FileHash -LiteralPath $downloadedApk -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($apk.Length -ne $release.size_bytes) { throw "Downloaded APK size mismatch" }
    if ($sha256 -ne $release.sha256) { throw "Downloaded APK hash mismatch" }

    if ($SyntheticReleaseFixture) {
        $expectedFixture = [System.Text.Encoding]::UTF8.GetBytes('CI synthetic hosting fixture; not an Android application')
        $actualFixture = [System.IO.File]::ReadAllBytes($downloadedApk)
        if ($release.version_code -ne 1 -or $release.version_name -cne 'fixture' -or
            [Convert]::ToBase64String($actualFixture) -cne [Convert]::ToBase64String($expectedFixture)) {
            throw "Downloaded bytes are not the exact synthetic hosting fixture"
        }
        Write-Output "Synthetic release download verified; no application or APK signature acceptance"
    } else {
        $buildTools = Get-ChildItem -LiteralPath (Join-Path $env:ANDROID_HOME "build-tools") -Directory |
            Sort-Object Name -Descending |
            Select-Object -First 1
        $apksignerName = if ($env:OS -eq "Windows_NT") { "apksigner.bat" } else { "apksigner" }
        $apksigner = Join-Path $buildTools.FullName $apksignerName
        & $apksigner verify --verbose $downloadedApk
        if ($LASTEXITCODE -ne 0) { throw "APK signature verification failed" }
    }

    Write-Output "Live diagnostics: $($receipt.report_id)"
    Write-Output "Live APK: $($release.version_name) ($($release.version_code))"
    Write-Output "SHA-256: $sha256"
} catch {
    $failure = $_
} finally {
    try {
        if ($openedDiagnostics) {
            & docker @compose exec -T zenptt-server python -m app.diagnostic_policy off | Out-Null
            if ($LASTEXITCODE -ne 0) { throw "Unable to close diagnostic collection" }
        }
        if (-not $RetainEvidence) {
            $batchId = if ($batch) { $batch.batchId } else { '-' }
            $cleanupScript = @'
import json
import pathlib
import sys

root = pathlib.Path("/data/diagnostics")
marker, batch = sys.argv[1:]
for path in root.glob("*.json"):
    try:
        report = json.loads(path.read_bytes()).get("report", {})
    except (OSError, ValueError):
        continue
    details = report.get("details", "")
    owned = isinstance(details, str) and marker in details.splitlines()
    if owned or (path.stem == batch and report.get("batchId") == batch):
        path.unlink()
        if path.exists():
            raise RuntimeError(f"Test diagnostic still exists: {path.name}")
'@
            & docker @compose exec -T zenptt-server python -c $cleanupScript $runMarker $batchId
            if ($LASTEXITCODE -ne 0) { throw "Unable to remove live test diagnostics" }
        }
    } catch { $cleanupError = $_.Exception.Message }
    try { [IO.File]::Delete($downloadedApk) }
    catch { $cleanupError = @($cleanupError, $_.Exception.Message) -join "`n" }
}
if ($cleanupError) { Write-Warning "Live-stack cleanup failed: $cleanupError" }
if ($failure) { throw $failure }
if ($cleanupError) { throw $cleanupError }
