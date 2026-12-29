param(
    [string]$GateScript = (Join-Path (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)) "scripts/test-web.ps1"),
    [string]$FailureEvidencePath
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$scriptRoot = Join-Path $repoRoot "scripts"
$fixtureRoot = Join-Path $repoRoot ("acceptance/artifacts/web-gate-fixtures/" + [guid]::NewGuid().ToString("N"))
if (-not $FailureEvidencePath) { $FailureEvidencePath = "$fixtureRoot.zip" }
$originalPath = $env:PATH
$originalCacheOwner = $env:ZENPTT_RELEASE_CACHE_OWNER
$originalFixture = $env:ZENPTT_GATE_FIXTURE
$originalMode = $env:ZENPTT_GATE_FIXTURE_MODE
$originalUrl = $env:ZENPTT_WEB_URL
$originalHosting = $env:ZENPTT_WEB_HOSTING
$originalProject = $env:ZENPTT_WEB_TEST_PROJECT
$originalLocation = (Get-Location).Path
$pwsh = (Get-Command pwsh -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
$passed = $false
$failureSaved = $false
New-Item -ItemType Directory -Path $fixtureRoot | Out-Null
try {
    Remove-Item Env:ZENPTT_RELEASE_CACHE_OWNER -ErrorAction SilentlyContinue
    foreach ($mode in @("success", "browser-failure", "occupied", "parent-evidence", "collection-failure", "cleanup-failure", "both-failures", "startup-failure", "existing-mount", "mount-cleanup-failure")) {
        $fixture = Join-Path $fixtureRoot $mode
        $pythonRelative = if ($IsWindows) { ".venv/Scripts/python.exe" } else { ".venv/bin/python" }
        foreach ($directory in @("scripts", "web", "shims", (Split-Path -Parent $pythonRelative))) {
            New-Item -ItemType Directory -Path (Join-Path $fixture $directory) | Out-Null
        }
        Copy-Item -LiteralPath $GateScript -Destination (Join-Path $fixture "scripts/test-web.ps1")
        Copy-Item -LiteralPath (Join-Path $scriptRoot "run-bounded.py") -Destination (Join-Path $fixture "scripts/run-bounded.py")
        Copy-Item -LiteralPath (Join-Path $scriptRoot "test-run.py") -Destination (Join-Path $fixture "scripts/test-run.py")
        Copy-Item -LiteralPath (Join-Path $repoRoot $pythonRelative) -Destination (Join-Path $fixture $pythonRelative)
        Copy-Item -LiteralPath (Join-Path $repoRoot ".venv/pyvenv.cfg") -Destination (Join-Path $fixture ".venv/pyvenv.cfg")
        Set-Content -LiteralPath (Join-Path $fixture "scripts/build-web.ps1") -Value 'param($ExportRoot); New-Item -ItemType Directory -Path "$ExportRoot/dist" -Force | Out-Null; Set-Content "$ExportRoot/dist/index.html" "<title>Fixture</title>"'
        if ($mode -eq "existing-mount") {
            New-Item -ItemType Directory -Path (Join-Path $fixture "web/dist/test-audio") -Force | Out-Null
            Set-Content -LiteralPath (Join-Path $fixture "web/dist/test-audio/preserved.txt") -Value "existing"
            Set-Content -LiteralPath (Join-Path $fixture "web/dist/index.html") -Value "existing build"
        }
        @'
Add-Content -LiteralPath (Join-Path $env:ZENPTT_GATE_FIXTURE "calls.log") -Value ("docker " + ($args -join " "))
if ($args[0] -eq 'context' -and $args[1] -eq 'show') { 'fixture'; exit 0 }
if ($args[0] -eq 'buildx') {
    $marker = Join-Path $env:ZENPTT_GATE_FIXTURE 'builder.json'
    if ($args[1] -eq 'ls' -and (Test-Path -LiteralPath $marker)) { Get-Content -LiteralPath $marker }
    if ($args[1] -eq 'create') {
        @{ Name=$args[[array]::IndexOf($args,'--name')+1]; Driver='docker-container'
           Nodes=@(@{ Name=$args[[array]::IndexOf($args,'--node')+1]; Endpoint='fixture' }) } |
            ConvertTo-Json -Compress -Depth 4 | Set-Content -LiteralPath $marker
    }
    if ($args[1] -eq 'rm') { Remove-Item -LiteralPath $marker }
    exit 0
}
if ($args -contains "config") {
    $project = $args[([array]::IndexOf($args, "-p") + 1)]
    @{ name = $project; services = @{ "zenptt-server" = @{ build = @{} } } } | ConvertTo-Json -Compress -Depth 4
}
if ($args[0] -eq 'container' -and $args[1] -eq 'ls') {
    if ($env:ZENPTT_GATE_FIXTURE_MODE -eq "occupied") { Write-Output "existing-container" }
    if (Test-Path -LiteralPath (Join-Path $env:ZENPTT_GATE_FIXTURE "container.marker")) { Write-Output "test-container" }
}
if ($args -contains "logs") {
    Write-Output "fixture-server-journal"
    if ($env:ZENPTT_GATE_FIXTURE_MODE -eq "collection-failure") { exit 7 }
}
if ($args -contains "up") {
    if (($args[-2..-1] -join ' ') -ne 'zenptt-server caddy') { throw "Unexpected service in the single-browser fixture" }
    foreach ($directory in @((Join-Path $env:ZENPTT_TEST_WEB_DIST "test-audio"), $env:ZENPTT_WEB_AUDIO_DIRECTORY)) {
        if (-not (Test-Path -LiteralPath $directory -PathType Container)) {
            throw "Missing bind mount directory before compose up: $directory"
        }
    }
    if ($env:ZENPTT_GATE_FIXTURE_MODE -eq "mount-cleanup-failure") {
        Set-Content -LiteralPath (Join-Path $env:ZENPTT_TEST_WEB_DIST "test-audio/unexpected.txt") -Value "retain"
    }
    Set-Content -LiteralPath (Join-Path $env:ZENPTT_WEB_AUDIO_DIRECTORY "audio-render-probe.js") -Value "fixture probe"
    Set-Content -LiteralPath (Join-Path $env:ZENPTT_GATE_FIXTURE "container.marker") -Value "started"
}
if ($args -contains "up" -and $env:ZENPTT_GATE_FIXTURE_MODE -eq "startup-failure") { exit 10 }
if ($args[0] -eq 'container' -and $args[1] -eq 'rm') {
    if ($env:ZENPTT_GATE_FIXTURE_MODE -in @("cleanup-failure", "both-failures")) { exit 9 }
    Remove-Item -LiteralPath (Join-Path $env:ZENPTT_GATE_FIXTURE "container.marker")
}
exit 0
'@ | Set-Content -LiteralPath (Join-Path $fixture "shims/docker.ps1")
        @'
if ($args[0] -eq "run") {
    $stage = $args[1] -replace '^test:', ''
    $index = [array]::IndexOf($args, "--output")
    if ($index -lt 0) { throw "Missing isolated output directory" }
    $output = $args[$index + 1]
    New-Item -ItemType Directory -Path $output -Force | Out-Null
    Set-Content -LiteralPath (Join-Path $output "marker.txt") -Value $stage
    if ($stage -eq "browser") {
        New-Item -ItemType Directory -Path (Join-Path $output "browser-diagnostics") | Out-Null
        Set-Content -LiteralPath (Join-Path $output "browser-diagnostics/page.json") -Value '{"fixture":true}'
    }
    Write-Output "Fixture $stage stdout"
    [Console]::Error.WriteLine("Fixture $stage stderr")
    if ($stage -eq "browser" -and $env:ZENPTT_GATE_FIXTURE_MODE -in @("browser-failure", "both-failures")) { exit 3 }
}
exit 0
'@ | Set-Content -LiteralPath (Join-Path $fixture "shims/npm.ps1")
        foreach ($name in @("docker", "npm")) {
            $shim = Join-Path $fixture "shims/$name.ps1"
            if ($IsWindows) {
                Set-Content -LiteralPath (Join-Path $fixture "shims/$name.cmd") -Value "@echo off`r`n`"$pwsh`" -NoProfile -File `"$shim`" %*"
            } else {
                $launcher = Join-Path $fixture "shims/$name"
                Set-Content -LiteralPath $launcher -Value "#!/bin/sh`nexec '$pwsh' -NoProfile -File '$shim' `"`$@`""
                & chmod +x $launcher
                if ($LASTEXITCODE -ne 0) { throw "Unable to prepare fixture executable" }
            }
        }
        $env:PATH = (Join-Path $fixture "shims") + [IO.Path]::PathSeparator + $originalPath
        $env:ZENPTT_GATE_FIXTURE = $fixture
        $env:ZENPTT_GATE_FIXTURE_MODE = $mode
        $env:ZENPTT_WEB_URL = "fixture-url"
        $env:ZENPTT_WEB_HOSTING = "fixture-hosting"
        $env:ZENPTT_WEB_TEST_PROJECT = "fixture-project"
        function global:Invoke-RestMethod { return @{ status = "ok" } }
        $caught = $null
        $selection = @{}
        if ($mode -eq 'parent-evidence') { $selection.EvidenceDirectory = Join-Path $fixture 'acceptance/artifacts/web-gate/child' }
        if ($mode -eq 'existing-mount') { $selection.UseExistingWebBuild = $true }
        try { & (Join-Path $fixture "scripts/test-web.ps1") @selection }
        catch { $caught = $_.Exception.Message }
        finally { Remove-Item Function:\Invoke-RestMethod }
        if ($env:ZENPTT_WEB_URL -ne "fixture-url" -or $env:ZENPTT_WEB_HOSTING -ne "fixture-hosting" -or $env:ZENPTT_WEB_TEST_PROJECT -ne "fixture-project" -or (Get-Location).Path -ne $originalLocation) {
            throw "Gate did not restore its environment/location: $mode"
        }
        $records = @(Get-ChildItem -LiteralPath (Join-Path $fixture "acceptance/artifacts/web-gate") -Filter result.json -Recurse)
        if ($records.Count -ne 1) { throw "Missing unique gate result: $mode" }
        $record = Get-Content -LiteralPath $records[0].FullName -Raw | ConvertFrom-Json
        $output = $records[0].DirectoryName
        $callsPath = Join-Path $fixture "calls.log"
        if (-not (Test-Path -LiteralPath $callsPath)) {
            throw "Web gate fixture did not start its command shim ($mode): $caught; primary error: $($record.primary_error)"
        }
        $calls = Get-Content -LiteralPath $callsPath
        $expectedSuccess = $mode -in @("success", "parent-evidence", "existing-mount")
        if (($record.status -eq "passed") -ne $expectedSuccess -or ([bool]$caught -eq $expectedSuccess)) { throw "Wrong gate outcome: $mode" }
        if ($mode -eq "occupied") {
            if ($calls -match ' up |container rm') { throw "Occupied stack was mutated" }
        } else {
            $logsIndex = [array]::FindIndex([string[]]$calls, [Predicate[string]]{ param($line) $line -match ' logs ' })
            $stopIndex = [array]::FindIndex([string[]]$calls, [Predicate[string]]{ param($line) $line -match 'container stop ' })
            $downIndex = [array]::FindIndex([string[]]$calls, [Predicate[string]]{ param($line) $line -match 'container rm ' })
            if ($logsIndex -lt 0 -or $stopIndex -le $logsIndex -or $downIndex -le $stopIndex) {
                throw "Expected journal collection, graceful stop, then removal: $mode"
            }
        }
        if ($mode -eq "parent-evidence") {
            foreach ($stage in @("browser", "restart")) {
                if (-not (Test-Path -LiteralPath (Join-Path $output "$stage/marker.txt"))) { throw "Lost $stage artifacts" }
                foreach ($stream in @("stdout", "stderr")) {
                    if (-not (Select-String -LiteralPath (Join-Path $output "$stage.$stream.log") -Pattern "Fixture $stage $stream" -Quiet)) { throw "Missing $stage $stream" }
                }
            }
            if (-not (Test-Path -LiteralPath (Join-Path $output "browser/browser-diagnostics/page.json"))) { throw "Restart erased audio diagnostics" }
        } elseif ($expectedSuccess -and @(Get-ChildItem -LiteralPath $output -Force).Name -ne "result.json") {
            throw "Successful stand-alone run must retain only its result: $mode"
        }
        if (Test-Path -LiteralPath (Join-Path $output "audio-probe")) { throw "Probe leaked: $mode" }
        if ($mode -in @("browser-failure", "both-failures") -and $record.primary_error -notmatch 'browser.*3') { throw "Primary browser failure was lost" }
        if ($mode -in @("cleanup-failure", "both-failures") -and ($record.cleanup_status -ne "failed" -or -not $record.cleanup_errors.Count)) { throw "Cleanup failure was lost" }
        if ($mode -eq "collection-failure" -and -not $record.collection_errors.Count) { throw "Collection failure was lost" }
        $mountPath = if ($mode -eq 'existing-mount') { Join-Path $fixture "web/dist/test-audio" } else { Join-Path $output "export/dist/test-audio" }
        $mountExists = Test-Path -LiteralPath $mountPath
        $retainMount = $mode -in @("existing-mount", "mount-cleanup-failure")
        if ($mountExists -ne $retainMount) { throw "Wrong mountpoint cleanup: $mode" }
        if ($mode -eq "existing-mount" -and (Get-Content -LiteralPath (Join-Path $fixture "web/dist/test-audio/preserved.txt")) -ne "existing") { throw "Existing mount data changed" }
        if ($mode -eq "mount-cleanup-failure" -and ($record.cleanup_status -ne "failed" -or -not $record.cleanup_errors.Count)) { throw "Mount cleanup failure was lost" }
        Write-Output "Web gate regression passed: $mode"
    }
    $passed = $true
} catch {
    # Keep original gate output and shim calls with the run that needs to diagnose the failure.
    $stream = [IO.File]::Open($FailureEvidencePath, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
    try {
        $archive = [IO.Compression.ZipArchive]::new($stream, [IO.Compression.ZipArchiveMode]::Create)
        try {
            foreach ($file in Get-ChildItem -LiteralPath $fixtureRoot -Recurse -Force -File) {
                $relative = [IO.Path]::GetRelativePath($fixtureRoot, $file.FullName).Replace('\', '/')
                if ($relative -notmatch '^[^/]+/(?:\.venv|scripts|shims)/') {
                    [IO.Compression.ZipFileExtensions]::CreateEntryFromFile($archive, $file.FullName, $relative) | Out-Null
                }
            }
        } finally { $archive.Dispose() }
    } finally { $stream.Dispose() }
    $failureSaved = $true
    Write-Output "Web gate failure evidence: $FailureEvidencePath"
    throw
} finally {
    $env:PATH = $originalPath
    $env:ZENPTT_RELEASE_CACHE_OWNER = $originalCacheOwner
    $env:ZENPTT_GATE_FIXTURE = $originalFixture
    $env:ZENPTT_GATE_FIXTURE_MODE = $originalMode
    $env:ZENPTT_WEB_URL = $originalUrl
    $env:ZENPTT_WEB_HOSTING = $originalHosting
    $env:ZENPTT_WEB_TEST_PROJECT = $originalProject
    if ($passed -or $failureSaved) {
        $resolved = [IO.Path]::GetFullPath($fixtureRoot)
        $allowed = [IO.Path]::GetFullPath((Join-Path $repoRoot "acceptance/artifacts/web-gate-fixtures")) + [IO.Path]::DirectorySeparatorChar
        if (-not $resolved.StartsWith($allowed, [StringComparison]::OrdinalIgnoreCase)) { throw "Unexpected fixture cleanup path" }
        Remove-Item -LiteralPath $resolved -Recurse -Force
    } else { Write-Output "Failed gate fixture retained: $fixtureRoot" }
}
exit 0
