param(
    [switch]$SyntheticReleaseFixture,
    [string]$BundleDirectory,
    [string]$CaddyBuildEvidence,
    [string]$ProjectName,
    [string]$PressureEvidenceDirectory,
    [string]$EvidenceDirectory
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$runId = [guid]::NewGuid().ToString("N")
if (-not $ProjectName) { $ProjectName = "zenptt-local-caddy-$runId" }
$output = if ($EvidenceDirectory) { [IO.Path]::GetFullPath($EvidenceDirectory) } else {
    Join-Path $repoRoot "acceptance/artifacts/caddy-stack/$runId"
}
$ownership = Join-Path $output "docker-ownership.json"
$lifecycle = Join-Path $PSScriptRoot "test-run.py"
$python = Join-Path $repoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python)) { $python = Join-Path $repoRoot ".venv/bin/python" }
$composeArguments = @("compose", "-p", $ProjectName, "--env-file", "server.local.env")
$releaseDirectory = Join-Path $repoRoot "server/releases"
$started = $false
$cleanupError = $null
$startedAt = [DateTime]::UtcNow.ToString("o")
New-Item -ItemType Directory -Path $output | Out-Null
Push-Location $repoRoot
try {
$fixtureServices = @{}
if ($SyntheticReleaseFixture) {
    if ($BundleDirectory) { throw "Synthetic fixtures cannot qualify a delivery bundle" }
    $releaseDirectory = Join-Path $output "releases"
    $fixtureScript = @"
import hashlib,json,pathlib
import sys
root=pathlib.Path(sys.argv[1])
root.mkdir()
apk=b'CI synthetic hosting fixture; not an Android application'
with (root/'zenptt-1.apk').open('xb') as stream: stream.write(apk)
with (root/'release.json').open('x') as stream:
    json.dump(dict(version_code=1,version_name='fixture',size_bytes=len(apk),sha256=hashlib.sha256(apk).hexdigest()),stream)
"@
    & $python -c $fixtureScript $releaseDirectory
    if ($LASTEXITCODE -ne 0) { throw "Synthetic release fixture preparation failed" }
    $fixtureServices["zenptt-server"] = @{ volumes = @(@{
        type = "bind"; source = $releaseDirectory; target = "/data/releases"; read_only = $true
    }) }
}
if ($env:ZENPTT_TEST_WEB_DIST) {
    $fixtureServices.caddy = @{ volumes = @(@{
        type = "bind"; source = $env:ZENPTT_TEST_WEB_DIST; target = "/srv/web"; read_only = $true
    }) }
}
if ($fixtureServices.Count) {
    $override = Join-Path $output "compose-fixture.json"
    @{ services = $fixtureServices } | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $override
    $composeArguments += @("-f", "compose.yaml", "-f", $override)
}
$releaseMetadata = Join-Path $releaseDirectory "release.json"
$release = if (Test-Path -LiteralPath $releaseMetadata) {
    Get-Content -LiteralPath $releaseMetadata -Raw | ConvertFrom-Json
} else { $null }
$publishedApk = if ($release) {
    Join-Path $releaseDirectory ("zenptt-{0}.apk" -f $release.version_code)
} else { $null }
$diagnosticsClientLimitLine = Get-Content -LiteralPath (Join-Path $repoRoot "server.local.env") |
    Where-Object { $_ -match '^DIAGNOSTICS_MAX_UPLOADS_PER_CLIENT_PER_MINUTE=' } |
    Select-Object -First 1
if (-not $diagnosticsClientLimitLine) {
    throw "DIAGNOSTICS_MAX_UPLOADS_PER_CLIENT_PER_MINUTE is missing"
}
$diagnosticsClientLimit = [int]$diagnosticsClientLimitLine.Substring(
    $diagnosticsClientLimitLine.IndexOf('=') + 1
)
    if ($PSBoundParameters.ContainsKey("CaddyBuildEvidence")) { throw "CaddyBuildEvidence was removed; use the pinned upstream image." }
    if ($BundleDirectory) {
        $frozenCompose = & $python -c "import zipfile,sys; print(zipfile.ZipFile(sys.argv[1]).read('compose.yaml').decode(),end='')" (Join-Path $BundleDirectory "zenptt-server.zip")
        if ($LASTEXITCODE -ne 0 -or ($frozenCompose -join "`n").Trim() -ne (Get-Content (Join-Path $repoRoot "compose.yaml") -Raw).Replace("`r`n", "`n").Trim()) {
            throw "Frozen candidate Compose differs from the checked source"
        }
    }
    & (Join-Path $repoRoot "tests/deployment/test-support-fixtures.ps1")
    if ($LASTEXITCODE -ne 0) { throw "Controlled support collection checks failed" }
    if (-not $publishedApk -or -not (Test-Path -LiteralPath $publishedApk -PathType Leaf)) {
        throw "The exact previously authorized published APK is required before the Caddy gate"
    }

    & docker @composeArguments config --quiet
    if ($LASTEXITCODE -ne 0) { throw "Compose configuration is invalid" }

    $config = (& docker @composeArguments config --format json) | ConvertFrom-Json
    if ($null -ne $config.services."zenptt-server".ports) {
        throw "The application server port must not be published"
    }
    if (@($config.services.caddy.ports).Count -ne 2) {
        throw "Caddy must publish HTTP and HTTPS ports"
    }
    $httpPort = @($config.services.caddy.ports |
        Where-Object { $_.target -eq 80 -and $_.protocol -eq "tcp" })
    if ($httpPort.Count -ne 1 -or $httpPort[0].published -notmatch '^\d+$') {
        throw "Caddy must publish one HTTP port"
    }
    $serverUrl = "http://127.0.0.1:$($httpPort[0].published)"
    if ($config.services."zenptt-server".mem_limit -ne 805306368 -or
        $config.services."zenptt-server".pids_limit -ne 128) {
        throw "Application server resource limits are invalid"
    }
    if ($config.services.caddy.mem_limit -ne 268435456 -or
        $config.services.caddy.pids_limit -ne 64) {
        throw "Caddy resource limits are invalid"
    }
    if ($config.services."echo-supervisor".mem_limit -ne 268435456 -or
        $config.services."echo-supervisor".pids_limit -ne 32) {
        throw "Echo supervisor resource limits are invalid"
    }
    $serverConfig = $config.services."zenptt-server"
    $caddyConfig = $config.services.caddy
    if (-not $serverConfig.read_only -or
        $serverConfig.cap_drop -notcontains "ALL" -or
        $serverConfig.security_opt -notcontains "no-new-privileges:true" -or
        $serverConfig.tmpfs -notcontains "/tmp:rw,noexec,nosuid,nodev,size=16m"
    ) {
        throw "Application server filesystem and privilege restrictions are invalid"
    }
    if (-not $caddyConfig.read_only -or
        $caddyConfig.cap_drop -notcontains "ALL" -or
        $caddyConfig.cap_add -notcontains "NET_BIND_SERVICE" -or
        $caddyConfig.security_opt -notcontains "no-new-privileges:true" -or
        $caddyConfig.tmpfs -notcontains "/tmp:rw,noexec,nosuid,nodev,size=16m"
    ) {
        throw "Caddy filesystem and privilege restrictions are invalid"
    }


    & $python $lifecycle prepare $ownership $ProjectName @composeArguments
    if ($LASTEXITCODE -ne 0) { throw "Unable to establish Caddy Docker ownership" }
    $started = $true
    $builder = & $python $lifecycle select-builder $ownership --compose
    if ($LASTEXITCODE) { throw "Cannot reserve Caddy fixture builder" }
    & $python (Join-Path $PSScriptRoot "run-bounded.py") 300 docker @composeArguments build --builder $builder
    if ($LASTEXITCODE) { throw "Compose build failed" }
    & $python (Join-Path $PSScriptRoot "run-bounded.py") 300 docker @composeArguments up -d --no-build
    if ($LASTEXITCODE -ne 0) { throw "Compose startup failed" }
    $expectedImage = $config.services.caddy.image
    if ($expectedImage -notmatch '^caddy:[^\s]+@sha256:[a-f0-9]{64}$' -or $config.services.caddy.build) { throw "Caddy must use pinned upstream image" }
    $expectedImageId = & docker image inspect --format '{{.Id}}' $expectedImage
    $containerId = & docker @composeArguments ps -q caddy
    $actualImageId = & docker inspect --format '{{.Image}}' $containerId
    if ($LASTEXITCODE -ne 0 -or -not $expectedImageId -or $actualImageId -ne $expectedImageId) { throw "Running Caddy image differs" }

    $healthy = $false
    foreach ($attempt in 1..30) {
        try {
            $health = Invoke-RestMethod -Uri "$serverUrl/health" -TimeoutSec 3
            if ($health.status -eq "ok") {
                $healthy = $true
                break
            }
        } catch {
            Start-Sleep -Seconds 1
        }
    }
    if (-not $healthy) { throw "Caddy health check failed" }

    $homeResponse = Invoke-WebRequest -UseBasicParsing -Uri "$serverUrl/" -TimeoutSec 3
    if ($homeResponse.Content -notmatch '/web/assets/' -or
        $homeResponse.Headers["Cache-Control"] -ne "no-cache") {
        throw "Web home page is invalid"
    }
    $expectedHeaders = @{
        "Strict-Transport-Security" = "max-age=31536000"
        "X-Content-Type-Options" = "nosniff"
        "Referrer-Policy" = "no-referrer"
    }
    foreach ($entry in $expectedHeaders.GetEnumerator()) {
        if ($homeResponse.Headers[$entry.Key] -ne $entry.Value) {
            throw "Missing or invalid $($entry.Key) header"
        }
    }
    if ($homeResponse.Headers["Content-Security-Policy"] -notmatch "frame-ancestors 'none'" -or
        $homeResponse.Headers["Server"]) {
        throw "Caddy security headers are invalid"
    }
    $webResponse = Invoke-WebRequest -UseBasicParsing -Uri "$serverUrl/web/" -TimeoutSec 3
    if ($webResponse.Content -ne $homeResponse.Content) { throw "Root and /web/ must serve the same client" }
    if ($webResponse.Content -notmatch '/web/assets/' -or $webResponse.Headers["Cache-Control"] -ne "no-cache") {
        throw "Production web entry or cache policy is invalid"
    }
    if ($webResponse.Content -notmatch '/web/manifest\.webmanifest' -or
        $webResponse.Content -notmatch '/web/icons/apple-touch-icon\.png') {
        throw "Production web entry is missing install metadata"
    }
    if ($webResponse.Headers["Content-Security-Policy"] -notmatch "manifest-src 'self'" -or
        $webResponse.Headers["Content-Security-Policy"] -notmatch "img-src 'self'") {
        throw "Production web CSP does not allow install metadata"
    }
    $webManifestResponse = Invoke-WebRequest -UseBasicParsing -Uri "$serverUrl/web/manifest.webmanifest" -TimeoutSec 3
    $webManifestText = if ($webManifestResponse.Content -is [byte[]]) {
        [System.Text.Encoding]::UTF8.GetString($webManifestResponse.Content)
    } else {
        $webManifestResponse.Content
    }
    $webManifest = $webManifestText | ConvertFrom-Json
    if ($webManifestResponse.Headers["Cache-Control"] -ne "no-cache" -or
        $webManifestResponse.Headers["Content-Type"] -notmatch '^application/manifest\+json' -or
        $webManifest.id -ne "/web/" -or $webManifest.start_url -ne "/web/" -or
        $webManifest.scope -ne "/" -or $webManifest.display -ne "standalone") {
        throw "Web app manifest is invalid"
    }
    foreach ($webIcon in @("apple-touch-icon.png", "zenptt-192.png", "zenptt-512.png")) {
        $iconResponse = Invoke-WebRequest -UseBasicParsing -Uri "$serverUrl/web/icons/$webIcon" -TimeoutSec 3
        if ($iconResponse.Headers["Content-Type"] -notmatch '^image/png' -or
            $iconResponse.Headers["Cache-Control"] -ne "no-cache") {
            throw "Web app icon is invalid: $webIcon"
        }
    }

    $healthResponse = Invoke-WebRequest -UseBasicParsing -Uri "$serverUrl/health" -TimeoutSec 3
    foreach ($entry in $expectedHeaders.GetEnumerator()) {
        if ($healthResponse.Headers[$entry.Key] -ne $entry.Value) {
            throw "Missing or invalid $($entry.Key) header on proxied responses"
        }
    }
    if ($healthResponse.Headers["Server"]) {
        throw "Proxied responses must not expose a Server header"
    }

    $caddyLogs = & docker @composeArguments logs --since 2m caddy
    $caddyLogText = $caddyLogs -join "`n"
    if ($LASTEXITCODE -ne 0 -or $caddyLogText -notmatch '"uri":"/health"') {
        throw "Caddy access log does not contain the health request"
    }

    Add-Type -AssemblyName System.Net.Http
    $httpClient = [System.Net.Http.HttpClient]::new()
    $openApiResponse = $httpClient.GetAsync("$serverUrl/openapi.json").GetAwaiter().GetResult()
    try {
        if ([int]$openApiResponse.StatusCode -ne 404) {
            throw "OpenAPI schema must not be public"
        }
    } finally {
        $openApiResponse.Dispose()
    }
    foreach ($internalPath in @("/internal", "/internal/echo/status", "/internal/echo/control")) {
        $internalResponse = $httpClient.GetAsync("$serverUrl$internalPath").GetAwaiter().GetResult()
        try {
            if ([int]$internalResponse.StatusCode -ne 404) {
                throw "Internal route must not be public: $internalPath"
            }
        } finally {
            $internalResponse.Dispose()
        }
    }
    $rangeRequest = [System.Net.Http.HttpRequestMessage]::new(
        [System.Net.Http.HttpMethod]::Get,
        "$serverUrl/app/releases/$($release.version_code)/download"
    )
    $rangeRequest.Headers.Range = [System.Net.Http.Headers.RangeHeaderValue]::new(0, 3)
    try {
        $rangeResponse = $httpClient.SendAsync($rangeRequest).GetAwaiter().GetResult()
        $rangeContent = $rangeResponse.Content.ReadAsByteArrayAsync().GetAwaiter().GetResult()
        if ([int]$rangeResponse.StatusCode -ne 206 -or
            $rangeContent.Length -ne 4 -or
            $rangeResponse.Content.Headers.ContentRange.ToString() -ne "bytes 0-3/$((Get-Item -LiteralPath $publishedApk).Length)") {
            throw "Caddy must preserve Range and return a partial APK"
        }
    } finally {
        $rangeRequest.Dispose()
        $httpClient.Dispose()
    }

    & (Join-Path $repoRoot "tests/deployment/test-live-stack.ps1") -ServerUrl $serverUrl -ProjectName $ProjectName -SyntheticReleaseFixture:$SyntheticReleaseFixture -RetainEvidence
    if ($LASTEXITCODE -ne 0) { throw "Live Caddy stack checks failed" }

    $scenario = "tests/local/observations"
    $pressureFiles = @(
        "$scenario/runner/caddy-pressure.py", "$scenario/check-caddy-dispatch.py",
        "scripts/test-headless-live.py", "tests/protocol_v5/policy.json"
    )
    $pressureMounts = @(foreach ($file in $pressureFiles) { "-v"; "${repoRoot}/${file}:/check/${file}:ro" })
    $pressureCommand = @("echo-supervisor", "python", "/check/$scenario/runner/caddy-pressure.py",
        "--peer-source", "/check/scripts/test-headless-live.py")
    if ($PressureEvidenceDirectory) {
        $pressureOutput = (Resolve-Path -LiteralPath $PressureEvidenceDirectory).Path
        $pressureMounts += @("-v", "${pressureOutput}:/pressure-output:rw")
        $pressureCommand += @("--output", "/pressure-output/capture")
    }
    & $python (Join-Path $repoRoot "scripts/run-bounded.py") 90 docker @composeArguments run --rm --no-deps -T @pressureMounts @pressureCommand
    if ($LASTEXITCODE -ne 0) { throw "Local Caddy public pressure check failed" }

    $serverLogs = & docker @composeArguments logs --since 2m zenptt-server
    $serverLogText = $serverLogs -join "`n"
    if ($LASTEXITCODE -ne 0 -or
        $serverLogText -notmatch '\bconnect session=' -or
        $serverLogText -notmatch '\bdisconnect session=') {
        throw "Connection lifecycle events are missing from server logs"
    }

    & docker @composeArguments restart zenptt-server
    if ($LASTEXITCODE -ne 0) { throw "Server restart before forwarding-header test failed" }

    $healthy = $false
    foreach ($attempt in 1..30) {
        try {
            $health = Invoke-RestMethod -Uri "$serverUrl/health" -TimeoutSec 3
            if ($health.status -eq "ok") {
                $healthy = $true
                break
            }
        } catch {
            Start-Sleep -Seconds 1
        }
    }
    if (-not $healthy) { throw "Caddy health check after server restart failed" }

    & $python (Join-Path $repoRoot "tests/deployment/test-forwarded-client-limit.py") `
        $serverUrl $diagnosticsClientLimit
    if ($LASTEXITCODE -ne 0) { throw "Forwarded client limit check failed" }

    & (Join-Path $repoRoot "tests/deployment/test-support-bundle.ps1") -ProjectName $ProjectName
    if ($LASTEXITCODE -ne 0) { throw "Support bundle checks failed" }

    $commandLine = & docker @composeArguments exec -T zenptt-server python -c "print(open('/proc/1/cmdline','rb').read().replace(b'\0',b' ').decode())"
    if ($LASTEXITCODE -ne 0 -or $commandLine -notmatch "python.*-m app.run") {
        throw "Server is not running through the resource-limited launcher"
    }

} catch {
    $failure = $_
    Write-Output $failure.Exception.ToString()
    if ($started) {
        try {
            & $python (Join-Path $PSScriptRoot "run-bounded.py") 30 docker @composeArguments logs --no-color --tail 200 2>&1 |
                Set-Content -LiteralPath (Join-Path $output "services.log")
            if ($LASTEXITCODE -ne 0) { throw "Caddy failure logs could not be collected" }
        } catch { $collectionError = $_.Exception.Message }
    }
} finally {
    try {
        if (Test-Path -LiteralPath $ownership) {
            try {
                $message = & $python $lifecycle cleanup $ownership 2>&1
                if ($LASTEXITCODE -ne 0) { throw ($message -join "`n") }
            } catch { $cleanupError = $_.Exception.Message }
        }
        if (-not $failure -and -not $cleanupError) {
            & $python $lifecycle prune $output
            if ($LASTEXITCODE -ne 0) { $cleanupError = "Unable to remove successful Caddy working files" }
        }
        $status = if ($failure -or $cleanupError -or $collectionError) { "failed" } else { "passed" }
        $result = [ordered]@{
            run_id = $runId; project = $ProjectName; started_at = $startedAt; finished_at = [DateTime]::UtcNow.ToString("o")
            build_id = $expectedImageId; status = $status
            checks = @(if (-not $failure) { "Caddy live stack, frozen image, client delivery and support" })
            primary_error = if ($failure) { $failure.Exception.ToString() } else { $null }
            collection_errors = @($collectionError | Where-Object { $_ })
            cleanup_errors = @($cleanupError | Where-Object { $_ })
            cleanup_status = if ($cleanupError) { "failed" } else { "complete" }
        }
        $temporary = Join-Path $output ".result.tmp"
        $result | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $temporary
        [IO.File]::Move($temporary, (Join-Path $output "result.json"), $true)
    } finally { Pop-Location }
}
if ($failure) { throw $failure }
if ($cleanupError) { throw "Caddy stack cleanup failed. See $output" }
Write-Output "Local Caddy stack passed at $serverUrl"
