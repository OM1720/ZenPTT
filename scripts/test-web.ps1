param([switch]$UseExistingWebBuild, [switch]$UseExistingDependencies,
      [switch]$FunctionalOnly, [string]$FunctionalReport,
      [ValidateSet("calibrate", "measure")][string]$TimingPhase,
      [string]$ProjectName, [string]$EvidenceDirectory, [string]$WebDist)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$runId = [guid]::NewGuid().ToString("N")
if ($TimingPhase -and ($FunctionalOnly -or -not $UseExistingWebBuild -or -not $ProjectName)) {
    throw "Timing requires the accepted Web build and a separate Compose project"
}
if (-not $ProjectName) { $ProjectName = "check-$runId-web" }
if ($ProjectName -notmatch '^[a-z0-9][a-z0-9_-]+$') { throw "Invalid Web test project" }
if (-not $TimingPhase -and $ProjectName -notmatch '^check-[a-z0-9-]+-web$') {
    throw "Browser and restart scenarios require an isolated check-*-web project"
}
$compose = @("compose", "-p", $ProjectName, "--env-file", "server.local.env", "-f", "compose.yaml", "-f", "web/compose.test.yaml")
$previousUrl = $env:ZENPTT_WEB_URL
$previousHosting = $env:ZENPTT_WEB_HOSTING
$previousProject = $env:ZENPTT_WEB_TEST_PROJECT
$previousReport = $env:PLAYWRIGHT_JSON_OUTPUT_FILE
$previousAudio = $env:ZENPTT_WEB_AUDIO_DIRECTORY
$previousDist = $env:ZENPTT_TEST_WEB_DIST
$previousReleaseDirectory = $env:ZENPTT_WEB_RELEASE_DIRECTORY
$previousJob = $env:ZENPTT_TEST_JOB
if ($FunctionalOnly -and -not $FunctionalReport) { throw "FunctionalOnly requires FunctionalReport" }
$output = if ($EvidenceDirectory) { [IO.Path]::GetFullPath($EvidenceDirectory) } else {
    Join-Path $repoRoot "acceptance/artifacts/web-gate/$runId"
}
New-Item -ItemType Directory -Path $output -ErrorAction Stop | Out-Null
$python = Join-Path $repoRoot ".venv/Scripts/python.exe"
if (-not (Test-Path -LiteralPath $python)) { $python = Join-Path $repoRoot ".venv/bin/python" }
$result = [ordered]@{
    run_id = $runId; project = $ProjectName; build_id = $null
    started_at = [DateTime]::UtcNow.ToString("o")
    stages = @(); primary_error = $null; collection_errors = @(); cleanup_errors = @()
    cleanup_status = "pending"
}
$lifecycle = Join-Path $PSScriptRoot "test-run.py"
$ownership = Join-Path $output "docker-ownership.json"
$audioDirectory = Join-Path $output "audio-probe"
$stackStarted = $false
$ownedAudioMount = $false
if ($WebDist -and -not $UseExistingWebBuild) { throw "WebDist requires UseExistingWebBuild" }
$webDist = if ($WebDist) { [IO.Path]::GetFullPath($WebDist) } elseif ($UseExistingWebBuild) {
    Join-Path $repoRoot "web/dist"
} else { Join-Path $output "export/dist" }
$audioMount = Join-Path $webDist "test-audio"
$failure = $null

function Invoke-BoundedDocker([string[]]$Arguments, [string]$Name, [int]$Timeout = 45) {
    $dockerPath = (Get-Command docker -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
    New-Item -ItemType File -Path (Join-Path $output "$Name.stdout.log") -Force | Out-Null
    & $python (Join-Path $PSScriptRoot "run-bounded.py") $Timeout $dockerPath @Arguments `
        2> (Join-Path $output "$Name.stderr.log") |
        Tee-Object -FilePath (Join-Path $output "$Name.stdout.log")
    if ($LASTEXITCODE -ne 0) { throw "$Name failed with exit code $LASTEXITCODE" }
}

function Write-Result {
    $target = Join-Path $output "result.json"
    $temporary = Join-Path $output ".result.tmp"
    $result | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $temporary
    [IO.File]::Move($temporary, $target, $true)
}

Push-Location $repoRoot
try {
    if (-not (Test-Path -LiteralPath $python)) { throw "Project virtual environment is missing" }
    if ($FunctionalOnly) {
        $env:PLAYWRIGHT_JSON_OUTPUT_FILE = [IO.Path]::GetFullPath($FunctionalReport)
        foreach ($report in @($env:PLAYWRIGHT_JSON_OUTPUT_FILE, (Join-Path (Split-Path -Parent $env:PLAYWRIGHT_JSON_OUTPUT_FILE) 'web-restart.json'))) {
            if (Test-Path -LiteralPath $report) { throw "Existing functional report: $report" }
        }
    }
    New-Item -ItemType Directory -Path $audioDirectory | Out-Null
    $env:ZENPTT_WEB_AUDIO_DIRECTORY = $audioDirectory
    $env:ZENPTT_TEST_WEB_DIST = $webDist
    # Give the HTTP download assertion a known binary and metadata in this run.
    $releaseDirectory = (New-Item -ItemType Directory -Path (Join-Path $output "release-fixture")).FullName
    $fixtureApk = Join-Path $releaseDirectory "zenptt-1.apk"
    [IO.File]::WriteAllBytes($fixtureApk, [Text.Encoding]::ASCII.GetBytes("ZenPTT Web download fixture"))
    [ordered]@{
        version_code = 1; version_name = "1.0.0"
        sha256 = (Get-FileHash -LiteralPath $fixtureApk -Algorithm SHA256).Hash.ToLowerInvariant()
        size_bytes = (Get-Item -LiteralPath $fixtureApk).Length
    } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $releaseDirectory "release.json") -Encoding utf8
    $env:ZENPTT_WEB_RELEASE_DIRECTORY = $releaseDirectory
    $env:ZENPTT_TEST_JOB = $ProjectName
    & $python $lifecycle prepare $ownership $ProjectName @compose
    if ($LASTEXITCODE -ne 0) { throw "Unable to establish Web Docker ownership" }
    if (-not $UseExistingWebBuild) {
        & (Join-Path $PSScriptRoot "build-web.ps1") -ExportRoot (Join-Path $output "export")
        if ($LASTEXITCODE -ne 0) { throw "Pinned web build failed" }
    } elseif (-not (Test-Path -LiteralPath (Join-Path $webDist "index.html"))) {
        throw "Exact prebuilt web artifact is missing"
    }
    # Docker cannot create a nested destination inside the read-only static root.
    # Only own a newly created empty mountpoint; never remove existing build data.
    if (-not (Test-Path -LiteralPath $audioMount)) {
        New-Item -ItemType Directory -Path $audioMount | Out-Null
        $ownedAudioMount = $true
    } elseif (-not (Test-Path -LiteralPath $audioMount -PathType Container)) {
        throw "Audio observer mountpoint is not a directory"
    }
    $result.build_id = (Get-FileHash -LiteralPath (Join-Path $webDist "index.html")).Hash.ToLowerInvariant()
    $stackStarted = $true
    $builder = & $python $lifecycle select-builder $ownership --compose
    if ($LASTEXITCODE) { throw "Cannot reserve Web fixture builder" }
    Invoke-BoundedDocker ($compose + @("build", "--builder", $builder, "zenptt-server")) "compose-build" 600 | Out-Null
    Invoke-BoundedDocker ($compose + @("up", "-d", "--no-build", "zenptt-server", "caddy")) "compose-up" | Out-Null
    $ready = $false
    foreach ($attempt in 1..30) {
        try {
            $health = Invoke-RestMethod http://127.0.0.1:18081/health -TimeoutSec 2
            if ($health.status -eq "ok") { $ready = $true; break }
        } catch { Start-Sleep -Seconds 1 }
    }
    if (-not $ready) { throw "Web gate stack is not healthy" }
    $env:ZENPTT_WEB_URL = "http://127.0.0.1:18081"
    $env:ZENPTT_WEB_HOSTING = "1"
    $env:ZENPTT_WEB_TEST_PROJECT = $ProjectName
    Push-Location web
    try {
        if (-not $UseExistingDependencies) {
            & npm ci --no-audit --no-fund
            if ($LASTEXITCODE -ne 0) { throw "Locked browser test dependencies could not be installed" }
        } elseif (-not (Test-Path -LiteralPath "node_modules/@playwright/test/package.json")) {
            throw "Prepared browser dependencies are missing"
        }
        $stages = if ($TimingPhase) { @("timing-$TimingPhase") } else { @("browser", "restart") }
        foreach ($stage in $stages) {
            $stageOutput = Join-Path $output $stage
            $selection = @()
            if ($FunctionalOnly) { $selection += "--reporter=json" }
            if ($FunctionalOnly -and $stage -eq "restart") {
                $env:PLAYWRIGHT_JSON_OUTPUT_FILE = Join-Path (Split-Path -Parent $env:PLAYWRIGHT_JSON_OUTPUT_FILE) 'web-restart.json'
            }
            $npmPath = (Get-Command npm -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
            $testArgs = if ($TimingPhase) {
                @("exec", "playwright", "--", "test", "--project=timing", "--grep", $TimingPhase)
            } else { @("run", "test:$stage", "--") }
            New-Item -ItemType File -Path (Join-Path $output "$stage.stdout.log") -Force | Out-Null
            & $python (Join-Path $PSScriptRoot "run-bounded.py") 900 $npmPath @testArgs --output $stageOutput @selection `
                2> (Join-Path $output "$stage.stderr.log") |
                Tee-Object -FilePath (Join-Path $output "$stage.stdout.log")
            $exitCode = $LASTEXITCODE
            $result.stages += @{ name = $stage; exit_code = $exitCode; output = $stageOutput }
            if ($exitCode -ne 0) { throw "Production $stage scenarios failed ($exitCode)" }
            if ($TimingPhase) {
                $reportName = if ($TimingPhase -eq "calibrate") { "ptt-calibration.json" } else { "ptt-access.json" }
                $reports = @(Get-ChildItem -LiteralPath $stageOutput -Recurse -File -Filter $reportName)
                if ($reports.Count -ne 1) { throw "Expected one Web timing result: $reportName" }
                $observed = Get-Content -LiteralPath $reports[0].FullName -Raw | ConvertFrom-Json
                $result.measurement = if ($TimingPhase -eq "calibrate") {
                    @{ difference_ms = @($observed | ForEach-Object differenceMs)
                       recovered_hold_ms = @($observed | ForEach-Object recoveredHoldMs)
                       applied_hold_ms = @($observed | ForEach-Object { $_.delayed.appliedHoldMs }) }
                } else {
                    @{ observation = $observed.observation; network = $observed.network
                       attempts = $observed.observations.Count; p95_ms = $observed.p95Ms
                       fraction_within_product_pause = $observed.fractionWithinProductPause }
                }
            }
        }
    } finally { Pop-Location }
} catch {
    $failure = $_
    $result.primary_error = $_.Exception.Message
} finally {
    try {
        if ($stackStarted) {
            foreach ($collection in @(
                @{ name = "compose-logs"; arguments = @("logs", "--no-color", "--timestamps") },
                @{ name = "compose-state"; arguments = @("ps", "--all", "--format", "json") }
            )) {
                try { Invoke-BoundedDocker ($compose + $collection.arguments) $collection.name | Out-Null }
                catch { $result.collection_errors += $_.Exception.Message }
            }
        }
        Write-Result
        if (Test-Path -LiteralPath $ownership) {
            try {
                $message = & $python $lifecycle cleanup $ownership 2>&1
                if ($LASTEXITCODE -ne 0) { throw ($message -join "`n") }
            } catch { $result.cleanup_errors += $_.Exception.Message }
        }
        try {
            $probe = Join-Path $audioDirectory "audio-render-probe.js"
            [IO.File]::Delete($probe)
            if ([IO.Directory]::Exists($audioDirectory)) { [IO.Directory]::Delete($audioDirectory, $false) }
        } catch { $result.cleanup_errors += "Audio probe cleanup failed: $($_.Exception.Message)" }
        if ($ownedAudioMount) {
            try { [IO.Directory]::Delete($audioMount, $false) }
            catch { $result.cleanup_errors += "Audio mountpoint cleanup failed: $($_.Exception.Message)" }
        }
        $result.cleanup_status = if ($result.cleanup_errors.Count) { "failed" } else { "complete" }
        $result.finished_at = [DateTime]::UtcNow.ToString("o")
        $result.status = if ($failure -or $result.collection_errors.Count -or $result.cleanup_errors.Count) { "failed" } else { "passed" }
        if ($result.status -eq "passed" -and -not $EvidenceDirectory) {
            try {
                & $python $lifecycle prune $output
                if ($LASTEXITCODE -ne 0) { throw "Unable to remove successful Web working files" }
                foreach ($stage in $result.stages) { $stage.Remove("output") }
            } catch {
                $result.cleanup_errors += $_.Exception.Message
                $result.cleanup_status = "failed"
                $result.status = "failed"
            }
        }
        Write-Result
    } finally {
        $env:ZENPTT_WEB_URL = $previousUrl
        $env:ZENPTT_WEB_HOSTING = $previousHosting
        $env:ZENPTT_WEB_TEST_PROJECT = $previousProject
        $env:PLAYWRIGHT_JSON_OUTPUT_FILE = $previousReport
        $env:ZENPTT_WEB_AUDIO_DIRECTORY = $previousAudio
        $env:ZENPTT_TEST_WEB_DIST = $previousDist
        $env:ZENPTT_WEB_RELEASE_DIRECTORY = $previousReleaseDirectory
        $env:ZENPTT_TEST_JOB = $previousJob
        Pop-Location
        Write-Output "Web gate evidence: $output"
    }
}
if ($failure) { throw $failure }
if ($result.status -ne "passed") { throw "Web gate evidence collection or cleanup failed; see $output" }
if ($TimingPhase) { Write-Output "Web timing $TimingPhase passed" }
else { Write-Output "Production web gate passed" }
