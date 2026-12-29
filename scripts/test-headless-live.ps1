param([string[]]$Scenarios = @(
    "before_grant", "uplink:20", "burst_end", "terminal", "downlink:0", "contract", "echo"
), [switch]$CheckMetadataOnly, [switch]$FunctionalOnly, [string]$ProjectName, [string]$EvidenceDirectory)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$runId = [guid]::NewGuid().ToString("N")
$project = if ($ProjectName) { $ProjectName } else { "zenptt-headless-live-$runId" }
if ($project -notmatch '^[a-z0-9][a-z0-9_-]+$') { throw "Invalid Headless test project" }
$compose = @(
    "compose", "-p", $project, "--env-file", "server.local.env",
    "-f", "compose.yaml", "-f", "examples/qrz_bot/compose.yaml", "-f", "headless/compose.test.yaml",
    "--profile", "qrz-bot"
)

function Assert-ReceivedMetadata {
    param([object[]]$Sources, [object[]]$Observations, [string]$Scenario)
    if ($Scenario -notin @("downlink:0", "contract")) { throw "Unknown metadata scenario" }
    if ($Sources.Count -ne 2 -or $Observations.Count -ne 2 -or
        $Sources[0].burst_id -eq $Sources[1].burst_id) {
        throw "Expected exactly two distinct sources and two handler invocations"
    }
    for ($index = 0; $index -lt 2; $index++) {
        $source = $Sources[$index]
        $observed = $Observations[$index]
        foreach ($field in @("source_result", "final_next_sequence")) {
            if ($field -notin $observed.PSObject.Properties.Name) { throw "Missing nullable metadata field: $field" }
        }
        foreach ($field in @("burst_id", "burst_index", "first_sequence", "frames",
                "next_sequence", "resolved_next_sequence", "losses", "decode_errors", "incomplete", "closes_burst", "session_epoch", "pcm_sha256")) {
            if ($field -notin $observed.PSObject.Properties.Name -or $null -eq $observed.$field) {
                throw "Missing metadata field: $field"
            }
        }
        foreach ($field in @("burst_index", "first_sequence", "frames", "next_sequence", "resolved_next_sequence", "session_epoch")) {
            if (($observed.$field -isnot [int] -and $observed.$field -isnot [long]) -or
                $observed.$field -lt 0) { throw "Invalid metadata integer: $field" }
        }
        if ($observed.burst_id -ne $source.burst_id -or
            $observed.burst_index -ne $source.burst_index -or $source.result -ne "complete" -or
            -not $observed.closes_burst) {
            throw "Source identity or closing metadata differs"
        }
        if ($Scenario -eq "downlink:0" -and $index -eq 0) {
            if (-not $observed.incomplete -or $observed.source_result -eq "complete" -or
                $null -ne $observed.final_next_sequence -or $observed.frames -ne 0 -or
                $observed.first_sequence -ne 0 -or $observed.next_sequence -ne 0 -or
                $observed.resolved_next_sequence -ne 0 -or
                $observed.losses.Count -ne 0 -or $observed.decode_errors.Count -ne 0) {
                throw "Lost membership must close the empty accepted prefix as incomplete"
            }
        } else {
            if ($observed.incomplete -or $observed.first_sequence -ne 0 -or
                $observed.frames -ne $source.final_next_sequence -or
                $observed.next_sequence -ne $source.final_next_sequence -or
                $observed.final_next_sequence -ne $source.final_next_sequence -or
                $observed.resolved_next_sequence -ne $source.final_next_sequence -or
                $observed.source_result -ne "complete" -or
                $observed.losses -isnot [array] -or $observed.losses.Count -ne 0 -or
                $observed.decode_errors -isnot [array] -or $observed.decode_errors.Count -ne 0) {
                throw "Complete input metadata differs"
            }
            if (($Scenario -eq "contract") -and
                ($source.decoded_pcm_sha256 -cnotmatch '^[0-9a-f]{64}$' -or $observed.pcm_sha256 -cne $source.decoded_pcm_sha256)) {
                throw "Incoming PCM differs from independent decoding of the sent packets"
            }
        }
    }
    if ($Observations[1].session_epoch -le $Observations[0].session_epoch) {
        throw "Lost membership or restart did not advance the logical epoch"
    }
}

function Test-ReceivedMetadataChecks {
    $rejected = 0
    foreach ($scenario in @("downlink:0", "contract")) {
        $sources = @(
            [PSCustomObject]@{burst_id="first"; burst_index=7; final_next_sequence=1000; result="complete"},
            [PSCustomObject]@{burst_id="second"; burst_index=9; final_next_sequence=1; result="complete"}
        )
        $observations = @(
            [PSCustomObject]@{burst_id="first"; burst_index=7; first_sequence=0; frames=0; next_sequence=0; final_next_sequence=$null; resolved_next_sequence=0; incomplete=$true; closes_burst=$true;
                losses=@(); decode_errors=@(); source_result=$null; session_epoch=4; pcm_sha256=('a' * 64)},
            [PSCustomObject]@{burst_id="second"; burst_index=9; first_sequence=0; frames=1; next_sequence=1; final_next_sequence=1; resolved_next_sequence=1; incomplete=$false; closes_burst=$true;
                losses=@(); decode_errors=@(); source_result="complete"; session_epoch=5; pcm_sha256=('b' * 64)}
        )
        if ($scenario -eq "contract") {
            $sources[0].final_next_sequence = 32
            $sources[1].final_next_sequence = 64
            $sources[1].burst_index = 0
            $observations[0].first_sequence = 0
            $observations[0].frames = 32
            $observations[0].next_sequence = 32
            $observations[0].resolved_next_sequence = 32
            $observations[0].final_next_sequence = 32
            $observations[0].incomplete = $false
            $observations[0].source_result = "complete"
            $observations[1].frames = 64
            $observations[1].next_sequence = 64
            $observations[1].resolved_next_sequence = 64
            $observations[1].final_next_sequence = 64
            $observations[1].burst_index = 0
            $observations[1].session_epoch = 5
            $sources[0] | Add-Member decoded_pcm_sha256 ('a' * 64)
            $sources[1] | Add-Member decoded_pcm_sha256 ('b' * 64)
        }
        Assert-ReceivedMetadata -Sources $sources -Observations $observations -Scenario $scenario
        for ($index = 0; $index -lt 2; $index++) {
            $badValues = @{
                burst_id="wrong"; burst_index=($observations[$index].burst_index + 1);
                first_sequence=1; frames=99; losses=@([PSCustomObject]@{first_sequence=0; count=1});
                decode_errors=@(0); incomplete=(-not $observations[$index].incomplete); closes_burst=$false; session_epoch=$(if ($index -eq 0) {100} else {0})
            }
            if ($scenario -eq 'contract') { $badValues.pcm_sha256 = 'c' * 64 }
            foreach ($field in $badValues.Keys) {
                foreach ($omit in @($false, $true)) {
                    $corrupt = @($observations | ConvertTo-Json -Depth 6 | ConvertFrom-Json)
                    if ($omit) { $corrupt[$index].PSObject.Properties.Remove($field) }
                    else { $corrupt[$index].$field = $badValues[$field] }
                    $failed = $false
                    try { Assert-ReceivedMetadata -Sources $sources -Observations $corrupt -Scenario $scenario }
                    catch { $failed = $true }
                    if (-not $failed) { throw "Metadata oracle accepted $scenario/$index/$field/omit=$omit" }
                    $rejected++
                }
            }
        }
        foreach ($corrupt in @(@($observations[1], $observations[0]), @($observations[0], $observations[0]))) {
            $failed = $false
            try { Assert-ReceivedMetadata -Sources $sources -Observations $corrupt -Scenario $scenario }
            catch { $failed = $true }
            if (-not $failed) { throw "Metadata oracle accepted reordered or duplicate delivery" }
            $rejected++
        }
    }
    Write-Output "Metadata validation passed: two positive cases and $rejected rejected corruptions"
}

if ($CheckMetadataOnly) {
    Test-ReceivedMetadataChecks
    return
}

if ($FunctionalOnly -and $env:ZENPTT_V5_CAPTURE) {
    throw "Run the functional Headless battery locally"
}
if (-not $FunctionalOnly -and -not $env:ZENPTT_V5_CAPTURE) {
    throw "Run scripts/test-local.ps1 -Component Headless for local client checks."
}

$python = Join-Path $repoRoot ".venv/Scripts/python.exe"
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    $python = Join-Path $repoRoot ".venv/bin/python"
}
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Project virtual environment is missing: $python"
}

function Invoke-BoundedDocker {
    param(
        [string[]]$Arguments,
        [DateTime]$Deadline,
        [string]$Fault = "",
        [string]$Handler = "qrz"
    )
    $timeoutSeconds = [Math]::Ceiling(($Deadline - [DateTime]::UtcNow).TotalSeconds)
    if ($timeoutSeconds -le 0) {
        throw "Docker command started after its deadline: $($Arguments -join ' ')"
    }
    $previousFault = $env:ZENPTT_TEST_FAULT
    $previousMembershipFault = $env:ZENPTT_TEST_MEMBERSHIP_FAULT
    $previousHandler = $env:ZENPTT_TEST_HANDLER
    try {
        if ($Fault) { $env:ZENPTT_TEST_FAULT = $Fault }
        $env:ZENPTT_TEST_MEMBERSHIP_FAULT = if ($FunctionalOnly) { "leave" } else { "expiry" }
        $env:ZENPTT_TEST_HANDLER = $Handler
        $output = @(& $python (Join-Path $PSScriptRoot "run-bounded.py") $timeoutSeconds docker @Arguments 2>&1)
        if ($LASTEXITCODE -ne 0) {
            throw "Bounded Docker command failed with code ${LASTEXITCODE}: $($Arguments -join ' ')`n$($output -join "`n")"
        }
        if ([DateTime]::UtcNow -gt $Deadline) {
            throw "Docker command completed after its deadline: $($Arguments -join ' ')"
        }
        return $output
    } finally {
        $env:ZENPTT_TEST_FAULT = $previousFault
        $env:ZENPTT_TEST_MEMBERSHIP_FAULT = $previousMembershipFault
        $env:ZENPTT_TEST_HANDLER = $previousHandler
    }
}

function Save-HeadlessDiagnostics {
    param([string]$Service, [string]$Name, [DateTime]$Deadline)
    $target = Join-Path $output ($Name.Replace(':', '-') + ".diagnostics.log")
    try {
        $arguments = $compose + @("logs", "--no-color", $Service)
        $before = @(Invoke-BoundedDocker -Arguments $arguments -Deadline $Deadline |
            Where-Object { $_ -match 'headless_diagnostic_snapshot ' })
        Invoke-BoundedDocker -Arguments ($compose + @("kill", "--signal", "SIGUSR1", $Service)) `
            -Deadline $Deadline | Out-Null
        do {
            $snapshots = @(Invoke-BoundedDocker -Arguments $arguments -Deadline $Deadline |
                Where-Object { $_ -match 'headless_diagnostic_snapshot ' })
        } until ($snapshots.Count -gt $before.Count)
        $snapshots | Set-Content -LiteralPath $target
        # The runner retains its transcript even when the scenario fails.
        $snapshots | Select-Object -Skip $before.Count | Write-Output
    } catch {
        # Preserve failed collection explicitly without hiding the scenario's original error.
        $unavailable = @{jobId=$env:ZENPTT_TEST_JOB; buildId=$env:ZENPTT_BUILD_ID;
            available=$false; reason="snapshot_unavailable"} |
            ConvertTo-Json -Compress
        $unavailable | Set-Content -LiteralPath $target
        Write-Output "headless_diagnostic_snapshot $unavailable"
        Write-Warning "Diagnostic snapshot unavailable: $Service/$Name"
    }
}

$scenarioFailure = $null
$output = if ($EvidenceDirectory) { [IO.Path]::GetFullPath($EvidenceDirectory) } else {
    Join-Path $repoRoot "acceptance/artifacts/headless-live/$runId"
}
New-Item -ItemType Directory -Path $output | Out-Null
$lifecycle = Join-Path $PSScriptRoot "test-run.py"
$ownership = Join-Path $output "docker-ownership.json"
$result = [ordered]@{
    run_id = $runId; project = $project; started_at = [DateTime]::UtcNow.ToString("o")
    build_id = $null; checks = @(); primary_error = $null; cleanup_errors = @(); collection_errors = @()
}
Push-Location $repoRoot
try {
    $head = & git -C $repoRoot rev-parse --verify --quiet HEAD
    if ($LASTEXITCODE -eq 0) { $result.build_id = $head }
    elseif ($LASTEXITCODE -ne 1) { throw "Unable to identify local Git checkout" }
    $tlsBase = if ($env:ZENPTT_V5_CAPTURE) {
        Join-Path $env:ZENPTT_V5_CAPTURE "v5-debug-tls"
    } else { Join-Path $output "tls" }
    $tls = & $python (Join-Path $PSScriptRoot "headless-live-tls.py") prepare $tlsBase $project |
        ConvertFrom-Json
    if ($LASTEXITCODE -ne 0) { throw "Headless TLS fixture preparation failed" }
    $compose = $compose[0..($compose.Count - 3)] + @("-f", $tls.compose, "--profile", "qrz-bot")
    & $python $lifecycle prepare $ownership $project @compose
    if ($LASTEXITCODE -ne 0) { throw "Unable to establish Headless Docker ownership" }
    $buildDeadline = [DateTime]::UtcNow.AddSeconds(600)
    $builder = & $python $lifecycle select-builder $ownership --compose
    if ($LASTEXITCODE) { throw "Cannot reserve Headless fixture builder" }
    Invoke-BoundedDocker -Arguments ($compose + @("build", "--builder", $builder)) -Deadline $buildDeadline |
        Write-Output

    $tlsDeadline = [DateTime]::UtcNow.AddSeconds(90)
    Invoke-BoundedDocker -Arguments ($compose + @(
        "up", "-d", "--no-build", "--wait", "--wait-timeout", "60", "zenptt-server", "caddy"
    )) -Deadline $tlsDeadline | Write-Output
    $caddyId = @(Invoke-BoundedDocker -Arguments ($compose + @("ps", "-q", "caddy")) -Deadline $tlsDeadline)
    if ($caddyId.Count -ne 1) { throw "One owned Caddy container required" }
    $tlsEnd = ([DateTimeOffset]$tlsDeadline).ToUnixTimeMilliseconds() / 1000.0
    & $python (Join-Path $PSScriptRoot "run-bounded.py") `
        ([Math]::Ceiling(($tlsDeadline - [DateTime]::UtcNow).TotalSeconds)) `
        $python (Join-Path $PSScriptRoot "headless-live-tls.py") export $tls.directory $caddyId[0] $tlsEnd
    if ($LASTEXITCODE -ne 0) { throw "Headless TLS root export failed" }
    $tlsOptions = @()
    if (-not $FunctionalOnly) { $tlsOptions += '--timing-route' }
    Invoke-BoundedDocker -Arguments ($compose + @(
        "run", "--rm", "--no-deps", "-e", "PYTHONPATH=/app/src",
        "-e", "ZENPTT_V5_NATIVE_DIRECTORY=", "qrz-bot", "python", "/tls.py", "probe"
    ) + $tlsOptions) -Deadline $tlsDeadline | Write-Output
    $runDeadline = [DateTime]::UtcNow.AddSeconds(600)
    $firstScenario = $true
    $peerOptions = @()
    if ($FunctionalOnly) { $peerOptions += "--functional-only" }
    foreach ($scenario in $Scenarios) {
        if ($scenario -eq "echo") {
            $startupDeadline = [DateTime]::UtcNow.AddSeconds(90)
            if ($runDeadline -lt $startupDeadline) { $startupDeadline = $runDeadline }
            Invoke-BoundedDocker -Arguments ($compose + @(
                "rm", "-s", "-f", "qrz-bot", "echo-supervisor", "fault-proxy"
            )) -Deadline $startupDeadline | Write-Output
            Invoke-BoundedDocker -Arguments ($compose + @(
                "up", "-d", "--no-build", "--wait", "--wait-timeout", "60",
                "zenptt-server", "caddy", "fault-proxy", "echo-supervisor"
            )) -Deadline $startupDeadline -Fault "none" | Write-Output
            $scenarioDeadline = [DateTime]::UtcNow.AddSeconds(300)
            if ($runDeadline -lt $scenarioDeadline) { $scenarioDeadline = $runDeadline }
            $echoOutput = @(Invoke-BoundedDocker -Arguments ($compose + @(
                "run", "--rm", "--no-deps",
                "-v", "${repoRoot}/scripts/test-headless-live.py:/test.py:ro",
                "qrz-bot", "python", "/test.py", "--echo"
            ) + $peerOptions) -Deadline $scenarioDeadline -Fault "none")
            $echoOutput | Write-Output
            $expectedEcho = if ($FunctionalOnly) { "Echo live isolation passed: clients=2 responses=4" } else { "Echo response cadence measured" }
            if ($expectedEcho -notin $echoOutput) {
                throw "Echo isolation scenario failed"
            }
            Save-HeadlessDiagnostics -Service "echo-supervisor" -Name "echo-isolation" -Deadline $scenarioDeadline
            Invoke-BoundedDocker -Arguments ($compose + @(
                "rm", "-s", "-f", "echo-supervisor", "fault-proxy"
            )) -Deadline $scenarioDeadline | Write-Output
            Invoke-BoundedDocker -Arguments ($compose + @(
                "up", "-d", "--no-build", "--wait", "--wait-timeout", "60",
                "fault-proxy", "echo-supervisor"
            )) -Deadline $scenarioDeadline -Fault "echo_bot" | Write-Output
            $restartClient = "$project-echo-restart-client"
            Invoke-BoundedDocker -Arguments ($compose + @(
                "run", "-d", "--no-deps", "--name", $restartClient,
                "-v", "${repoRoot}/scripts/test-headless-live.py:/test.py:ro",
                "qrz-bot", "python", "/test.py", "--echo-restarts"
            ) + $peerOptions) -Deadline $scenarioDeadline | Write-Output
            $supervisorRestarted = $false
            $serverRestarted = $false
            do {
                $restartOutput = @(Invoke-BoundedDocker -Arguments @("logs", $restartClient) `
                    -Deadline $scenarioDeadline)
                $restartText = $restartOutput -join "`n"
                if ($restartText -match "Traceback") { throw $restartText }
                if (-not $supervisorRestarted -and $restartText -match "echo_supervisor_restart_ready") {
                    Invoke-BoundedDocker -Arguments ($compose + @("restart", "echo-supervisor")) `
                        -Deadline $scenarioDeadline -Fault "echo_bot" | Write-Output
                    $supervisorRestarted = $true
                }
                if (-not $serverRestarted -and $restartText -match "echo_server_restart_ready") {
                    Invoke-BoundedDocker -Arguments ($compose + @("restart", "zenptt-server")) `
                        -Deadline $scenarioDeadline -Fault "echo_bot" | Write-Output
                    $serverRestarted = $true
                }
                if ([DateTime]::UtcNow -ge $scenarioDeadline) {
                    throw "Echo restart scenario timed out: $restartText"
                }
            } until ($restartText -match "Echo restart recovery passed")
            $restartExitCode = Invoke-BoundedDocker -Arguments @("wait", $restartClient) `
                -Deadline $scenarioDeadline
            if ($restartExitCode -ne "0" -or -not $supervisorRestarted -or -not $serverRestarted -or
                $restartText -notmatch "echo_bot_fault_recovered") {
                throw "Echo restart client failed: $restartText"
            }
            $restartOutput = @(Invoke-BoundedDocker -Arguments @("logs", $restartClient) -Deadline $scenarioDeadline)
            $restartOutput | Write-Output
            $echoProxyLogs = @(Invoke-BoundedDocker -Arguments ($compose + @(
                "logs", "--no-color", "fault-proxy"
            )) -Deadline $scenarioDeadline -Fault "echo_bot")
            if (($echoProxyLogs -join "`n") -notmatch "fault_proxy_triggered scenario=echo_bot") {
                throw "Ticket-authenticated Echo bot fault did not trigger"
            }
            if ($FunctionalOnly -and ($echoProxyLogs -join "`n") -notmatch "fault_proxy_membership_left scenario=echo_bot") {
                throw "Echo bot membership was not removed by the server"
            }
            Save-HeadlessDiagnostics -Service "echo-supervisor" -Name "echo-restarts" -Deadline $scenarioDeadline
            Write-Output "Headless live scenario passed: echo"
            $result.checks += "echo"
            continue
        }
        $handler = if ($scenario -in @("downlink:0", "contract")) {
            "metadata"
        } else {
            "qrz"
        }
        $botService = "qrz-bot"
        if ([DateTime]::UtcNow -ge $runDeadline) {
            throw "Headless integration scenarios exceeded 600 seconds"
        }
        $startupDeadline = [DateTime]::UtcNow.AddSeconds(90)
        if ($runDeadline -lt $startupDeadline) { $startupDeadline = $runDeadline }
        if (-not $firstScenario) {
            Invoke-BoundedDocker -Arguments ($compose + @(
                "rm", "-s", "-f", "qrz-bot", "fault-proxy"
            )) -Deadline $startupDeadline -Fault $scenario -Handler $handler | Write-Output
        }
        $firstScenario = $false
        $services = @("zenptt-server", "caddy")
        $services += "fault-proxy"
        if ($scenario -ne "contract" -or -not $FunctionalOnly) { $services += $botService }
        Invoke-BoundedDocker -Arguments ($compose + @(
            "up", "-d", "--no-build", "--wait", "--wait-timeout", "60"
        ) + $services) -Deadline $startupDeadline -Fault $scenario -Handler $handler | Write-Output
        $scenarioDeadline = if ($scenario -eq "contract") {
            [DateTime]::UtcNow.AddSeconds(60)
        } else {
            $startupDeadline.AddSeconds(60)
        }
        if ($runDeadline -lt $scenarioDeadline) { $scenarioDeadline = $runDeadline }
        $clientArguments = $compose + @(
            "run", "--rm", "--no-deps",
            "-v", "${repoRoot}/scripts/test-headless-live.py:/test.py:ro",
            "qrz-bot", "python", "/test.py"
        )
        if ($scenario -eq "contract") {
            $clientName = "$project-contract-client"
            Invoke-BoundedDocker -Arguments ($compose + @(
                "run", "-d", "--no-deps", "--name", $clientName,
                "-v", "${repoRoot}/scripts/test-headless-live.py:/test.py:ro",
                "-v", "${repoRoot}/scripts/test-headless-contract.py:/contract.py:ro",
                "qrz-bot", "python", "/contract.py"
            ) + $peerOptions) -Deadline $scenarioDeadline -Fault $scenario -Handler $handler | Write-Output
            $botStarted = -not $FunctionalOnly
            $serverRestarted = $false
            do {
                $clientOutput = @(Invoke-BoundedDocker -Arguments @("logs", $clientName) `
                    -Deadline $scenarioDeadline)
                $clientText = $clientOutput -join "`n"
                if ($clientText -match "Traceback") { throw $clientText }
                if (-not $botStarted -and $clientText -match "contract_late_join_ready") {
                    Invoke-BoundedDocker -Arguments ($compose + @("up", "-d", "--no-build", "qrz-bot")) `
                        -Deadline $scenarioDeadline -Fault $scenario -Handler $handler | Write-Output
                    $botStarted = $true
                }
                if (-not $serverRestarted -and $clientText -match "contract_restart_ready") {
                    Invoke-BoundedDocker -Arguments ($compose + @("restart", "zenptt-server")) `
                        -Deadline $scenarioDeadline -Fault $scenario -Handler $handler | Write-Output
                    $serverRestarted = $true
                }
                if ([DateTime]::UtcNow -ge $scenarioDeadline) { throw "Contract scenario timed out: $clientText" }
            } until ($clientText -match "headless_live_result")
            $exitCode = Invoke-BoundedDocker -Arguments @("wait", $clientName) -Deadline $scenarioDeadline
            if ($exitCode -ne "0" -or -not $serverRestarted) { throw "Contract client failed: $clientText" }
            $clientOutput = @(Invoke-BoundedDocker -Arguments @("logs", $clientName) -Deadline $scenarioDeadline)
        } else {
            $clientArguments += $peerOptions
            if ($scenario -eq "downlink:0") { $clientArguments += "--membership-loss" }
            $remainingStartup = [Math]::Ceiling(($startupDeadline - [DateTime]::UtcNow).TotalSeconds)
            if ($remainingStartup -le 0) { throw "Live peer readiness exceeded 90-second startup budget: $scenario" }
            $clientArguments += "--startup-seconds=$remainingStartup"
            $clientOutput = @(Invoke-BoundedDocker -Arguments $clientArguments `
                -Deadline $scenarioDeadline -Fault $scenario -Handler $handler)
        }
        $clientOutput | Write-Output
        $clientResults = @(
            foreach ($line in $clientOutput) {
                if ($line -match 'headless_live_result (\{.*\})') {
                    $Matches[1] | ConvertFrom-Json
                }
            }
        )
        if ($clientResults.Count -ne 1) {
            throw "Expected one independent-client result, got $($clientResults.Count)"
        }
        $proxyLogs = Invoke-BoundedDocker -Arguments ($compose + @(
            "logs", "--no-color", "fault-proxy"
        )) -Deadline $scenarioDeadline -Fault $scenario -Handler $handler
        if ($scenario -ne "contract" -and ($proxyLogs -join "`n") -notmatch "fault_proxy_triggered scenario=$([regex]::Escape($scenario))") {
            throw "Fault condition did not trigger for scenario $scenario"
        }
        if ($FunctionalOnly -and $scenario -eq "downlink:0" -and ($proxyLogs -join "`n") -notmatch "fault_proxy_membership_left scenario=downlink:0") {
            throw "QRZ membership was not removed by the server"
        }
        Save-HeadlessDiagnostics -Service $botService -Name $scenario -Deadline $scenarioDeadline
        if (-not $FunctionalOnly) {
            Write-Output "Headless live scenario passed: $scenario"
            $result.checks += $scenario
            continue
        }
        $sources = @($clientResults[0].sources)
        $sourceIds = @($sources | ForEach-Object { $_.burst_id })
        if ($sourceIds.Count -ne 2 -or $sourceIds[0] -eq $sourceIds[1]) {
            throw "Independent client did not publish two distinct source burst IDs"
        }
        $botLogs = Invoke-BoundedDocker -Arguments ($compose + @(
            "logs", "--no-color", $botService
        )) -Deadline $scenarioDeadline -Fault $scenario -Handler $handler
        $responseResults = @(
            foreach ($line in $botLogs) {
                if ($line -match 'response_finished source=([^ ]+) status=([^ ]+) reason=([^ ]+)') {
                    [PSCustomObject]@{
                        source = $Matches[1]
                        status = $Matches[2]
                        reason = $Matches[3]
                    }
                }
            }
        )
        $botLogs | Where-Object { $_ -match 'response_finished source=|tail_observer_result ' } | Write-Output
        if ($responseResults.Count -ne 2) {
            throw "Expected exactly two runner results, got $($responseResults.Count)"
        }
        foreach ($sourceId in $sourceIds) {
            $matching = @($responseResults | Where-Object { $_.source -eq $sourceId })
            if (
                $matching.Count -ne 1 -or
                $matching[0].status -ne $(if ($scenario -eq "downlink:0" -and $sourceId -eq $sourceIds[0]) { "retained" } else { "sent" }) -or
                $matching[0].reason -ne $(if ($scenario -eq "downlink:0" -and $sourceId -eq $sourceIds[0]) { "session_lost" } else { "complete" })
            ) {
                throw "Source burst $sourceId did not produce its exact expected application outcome"
            }
        }
        if ($scenario -eq "terminal" -and ($proxyLogs -join "`n") -notmatch `
            "fault_proxy_upstream_end_forwarded scenario=terminal") {
            throw "The terminal scenario did not forward burst_end upstream"
        }
        if ($handler -eq "metadata") {
            $observations = @(
                foreach ($line in $botLogs) {
                    if ($line -match 'tail_observer_result (\{.*\})') {
                        $Matches[1] | ConvertFrom-Json
                    }
                }
            )
            Assert-ReceivedMetadata -Sources $sources -Observations $observations -Scenario $scenario
        }
        if ([DateTime]::UtcNow -gt $scenarioDeadline) {
            throw "Headless integration scenario exceeded 60 seconds: $scenario"
        }
        Write-Output "Headless functional scenario passed: $scenario"
        $result.checks += $scenario
    }
} catch {
    $scenarioFailure = $_
    $result.primary_error = $_.Exception.ToString()
} finally {
    try {
        if (Test-Path -LiteralPath $ownership) {
            try {
                if ($scenarioFailure) {
                    $snapshotDeadline = [DateTime]::UtcNow.AddSeconds(30)
                    Invoke-BoundedDocker -Arguments ($compose + @("logs", "--no-color")) -Deadline $snapshotDeadline |
                        Set-Content -LiteralPath (Join-Path $output "services.log")
                    foreach ($service in @("qrz-bot", "echo-supervisor")) {
                        Save-HeadlessDiagnostics -Service $service -Name ("teardown-" + $service) -Deadline $snapshotDeadline
                    }
                }
            } catch { $result.collection_errors += $_.Exception.Message }
            try {
                $message = & $python $lifecycle cleanup $ownership 2>&1
                if ($LASTEXITCODE -ne 0) { throw ($message -join "`n") }
            } catch { $result.cleanup_errors += $_.Exception.Message }
        }
        if (-not $scenarioFailure -and -not $result.cleanup_errors.Count -and -not $EvidenceDirectory) {
            try {
                & $python $lifecycle prune $output
                if ($LASTEXITCODE -ne 0) { throw "Unable to remove successful Headless working files" }
            } catch { $result.cleanup_errors += $_.Exception.Message }
        }
        $result.finished_at = [DateTime]::UtcNow.ToString("o")
        $result.cleanup_status = if ($result.cleanup_errors.Count) { "failed" } else { "complete" }
        $result.status = if ($scenarioFailure -or $result.cleanup_errors.Count -or $result.collection_errors.Count) { "failed" } else { "passed" }
        $temporary = Join-Path $output ".result.tmp"
        $result | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $temporary
        [IO.File]::Move($temporary, (Join-Path $output "result.json"), $true)
    } finally { Pop-Location }
}

if ($scenarioFailure) { throw $scenarioFailure }
if ($result.status -ne "passed") { throw "Headless collection or cleanup failed. See $output" }
Write-Output "Headless live integration passed"
