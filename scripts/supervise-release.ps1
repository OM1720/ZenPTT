param(
    [Parameter(Mandatory)][string]$SettingsPath,
    [Parameter(Mandatory)][string]$OutputDirectory,
    [Parameter(Mandatory)][string]$HostKey,
    [string]$SourceCommit,
    [string]$UpgradeFromRecord,
    [switch]$InitialRelease,
    [string]$Candidate,
    [string]$ReleaseApkProvenance,
    [string]$TargetEnv,
    [string]$SshTarget,
    [string]$ReleaseId
)
$ErrorActionPreference = 'Stop'
if ($SourceCommit -and [bool]$UpgradeFromRecord -eq [bool]$InitialRelease) {
    throw 'Select initial installation or an accepted upgrade baseline for committed-source acceptance'
}
if (-not $SourceCommit -and ($UpgradeFromRecord -or $InitialRelease)) {
    throw 'Supply SourceCommit for unattended committed-source acceptance'
}
if ([bool]$Candidate -eq [bool]$ReleaseApkProvenance -or ($Candidate -and $TargetEnv)) {
    throw 'Select an existing candidate or release APK provenance and an optional target environment'
}
$root = Split-Path -Parent $PSScriptRoot
$settings = Get-Content -LiteralPath $SettingsPath -Raw | ConvertFrom-Json
$serial = $settings.serial
$avdName = 'zenptt-local-api37-qpr2'
$python = Join-Path $root '.venv/Scripts/python.exe'
$bounded = Join-Path $PSScriptRoot 'run-bounded.py'
function Adb([string[]]$Arguments) {
    $observed = & $python -B $bounded 15 $settings.adb @Arguments
    if ($LASTEXITCODE) { throw "ADB command failed: $Arguments" }
    return $observed
}
if ($serial -cnotmatch '^emulator-[0-9]+$') { throw 'Expected a local emulator serial' }
$port = $serial -replace '^emulator-', ''
$registration = (Resolve-Path -LiteralPath $settings.'android-registration').Path
if ((Split-Path -Leaf $registration) -cnotmatch '^pid_([0-9]+)\.ini$') {
    throw 'Expected a timing AVD registration with its process ID'
}
$avdProcess = Get-Process -Id ([int]$Matches[1])
$null = $avdProcess.Handle
if ($avdProcess.ProcessName -cnotmatch '^qemu-system-x86_64[-a-z0-9]*$') {
    throw 'Registered timing process is not an Android emulator guest'
}
function Assert-TimingAvd {
    $registered = Get-Content -LiteralPath $registration
    if ($avdProcess.HasExited -or $registered -cnotcontains "port.serial=$port" -or
        $registered -cnotcontains "avd.name=$avdName" -or
        ((Adb @('-s',$serial,'emu','avd','name') | Select-Object -First 1) -as [string]).Trim() -cne $avdName -or
        $avdProcess.HasExited) { throw 'Lost ownership of the registered timing AVD' }
}
Assert-TimingAvd
$dir = (New-Item -ItemType Directory -Path $OutputDirectory -ErrorAction Stop).FullName
$env:DOCKER_CONTEXT = 'desktop-linux'
Remove-Item Env:BUILDX_BUILDER -ErrorAction SilentlyContinue
$env:GRADLE_OPTS = "$env:GRADLE_OPTS -Dorg.gradle.daemon=false".Trim()
$stdout = Join-Path $dir 'supervised-release.stdout.log'
$stderr = Join-Path $dir 'supervised-release.stderr.log'
$events = Join-Path $dir 'phase-observations.jsonl'
function Record([string]$event, $value) {
    @{when=[DateTime]::UtcNow.ToString('o');event=$event;detail=$value} |
        ConvertTo-Json -Compress -Depth 4 | Add-Content -LiteralPath $events
}
function Record-Failure([string]$event, [string]$message) {
    try { Record $event $message }
    catch { Write-Warning "${event}: $message (could not write phase observations)" }
}
function Emu([string]$action, [string]$want) {
    Assert-TimingAvd
    Adb @('-s',$serial,'emu','avd',$action) | Out-Null
    $status = (Adb @('-s',$serial,'emu','avd','status')) -join ' '
    if ($status -notmatch [regex]::Escape($want)) {
        throw "Unexpected AVD status after ${action}: $status"
    }
    Record $action $status
}
function Same-Process($process, [DateTime]$started) {
    try { return $process -and -not $process.HasExited -and
        [math]::Abs(($process.StartTime - $started).TotalMilliseconds) -lt 1 }
    catch { return $false }
}
$selected = [Collections.Generic.HashSet[string]]::new()
$arguments = @('-B', (Join-Path $PSScriptRoot 'release-to-stand.py'), '--android-settings',
    (Resolve-Path -LiteralPath $SettingsPath).Path, '--deploy', '--host-key', $HostKey)
if ($SourceCommit) {
    $arguments += @('--source-commit', $SourceCommit)
    if ($InitialRelease) { $arguments += '--initial-release' }
    else { $arguments += @('--upgrade-from-record', (Resolve-Path -LiteralPath $UpgradeFromRecord).Path) }
}
if ($Candidate) { $arguments += @('--candidate-record', (Resolve-Path -LiteralPath $Candidate).Path) }
else { $arguments += @('--release-apk-provenance', (Resolve-Path -LiteralPath $ReleaseApkProvenance).Path) }
if ($TargetEnv) { $arguments += @('--target-env', (Resolve-Path -LiteralPath $TargetEnv).Path) }
if ($SshTarget) { $arguments += @('--ssh-target', $SshTarget) }
if ($ReleaseId) { $arguments += @('--release-id', $ReleaseId) }
if ($arguments -match '[\r\n"]') { throw 'Unexpected quote or newline in release arguments' }
# Start-Process takes a Windows command line. Escape backslashes before the closing quote.
$quoted = ($arguments | ForEach-Object { '"' + ($_ -replace '(\\+)$','$1$1') + '"' }) -join ' '
$release = Start-Process -FilePath $python -ArgumentList $quoted -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardOutput $stdout -RedirectStandardError $stderr -PassThru
$paused = $false
$avdStopped = $false
$webSeen = $false
$observationsDone = $false
$runPath = $null
try {
    Record 'release-runner' $release.Id
    while (-not $release.HasExited) {
        $messages = if (Test-Path -LiteralPath $stdout) { Get-Content -LiteralPath $stdout -Raw -ErrorAction SilentlyContinue }
        if (-not $runPath -and $messages -match '(?m)^Release [^,]+, attempt (\d{14}-[a-f0-9]{12}):') {
            $runPath = Join-Path $root "acceptance/artifacts/releases/$($Matches[1])"
            Record 'attempt' $runPath
        }
        if ($runPath) {
            $battery = Join-Path $runPath 'local-battery.log'
            if (-not $webSeen) {
                $localLog = Get-Content -LiteralPath $battery -Raw -ErrorAction SilentlyContinue
                if ($localLog -match '(?m)^Running web\r?$') {
                    if ($localLog -match '(?m)^Running infrastructure\r?$' -or $messages -match '(?m)^build-candidate:') {
                        throw 'Missed the local Web isolation window'
                    }
                    # The pause can take effect even if its status response fails.
                    $paused = $true
                    Emu 'pause' 'virtual device is stopped'
                    $webSeen = $true
                }
            }
            # Both fresh construction and candidate reuse publish this phase.
            if ($paused -and $messages -match '(?m)^build-candidate:') {
                Emu 'resume' 'virtual device is running'
                $paused = $false
            }
            $measure = Join-Path $runPath 'timing/android-measure/result.json'
            if (-not $avdStopped) {
                $m = $null
                $raw = Get-Content -LiteralPath $measure -Raw -ErrorAction SilentlyContinue
                if ($raw) {
                    try { $m = ConvertFrom-Json -InputObject $raw }
                    catch {
                        # The writer may still be completing a directly written result.
                        if ($messages -match '(?m)^web-calibrate-1:') { throw }
                    }
                }
                if ($m) {
                    $baseline = Get-Content -LiteralPath (Join-Path $runPath 'local/result.json') -Raw | ConvertFrom-Json
                    if ($m.cleaned -ne $true -or $m.measurement.passed -ne $true -or $m.source_sha256 -cne $baseline.source_sha256) {
                        throw 'Android timing evidence failed its identity or completion check'
                    }
                    if (-not $webSeen -or $paused) { throw 'Android timing started without resuming the Web isolation' }
                    Assert-TimingAvd
                    Adb @('-s',$serial,'emu','kill') | Out-Null
                    $deadline = [DateTime]::UtcNow.AddSeconds(35)
                    do {
                        $listed = (Adb @('devices','-l')) -match "^$([regex]::Escape($serial))\s"
                        if (-not $listed -and $avdProcess.HasExited -and -not (Test-Path -LiteralPath $registration)) { break }
                        Start-Sleep -Milliseconds 250
                    } while ([DateTime]::UtcNow -lt $deadline)
                    if ($listed -or -not $avdProcess.HasExited -or (Test-Path -LiteralPath $registration)) {
                        throw 'Owned AVD teardown did not complete'
                    }
                    $avdStopped = $true
                    Record 'avd-stopped-after-android-measure' $m.source_sha256
                } elseif ($messages -match '(?m)^web-calibrate-1:') {
                    throw 'Missing completed Android timing evidence before Web timing'
                }
            }
            if ($messages -match '(?m)^headless-calibrate-1:') {
                if (-not ($webSeen -and $avdStopped)) { throw 'Incomplete local isolation observations' }
                $observationsDone = $true
                Record 'phase-observations-complete' $runPath
                break
            }
        }
        if ($paused -or $avdStopped) {
            $tree = @{ ([uint32]$release.Id) = $release.StartTime }
            $processes = @(Get-CimInstance Win32_Process | Where-Object CreationDate)
            do {
                $added = $false
                foreach ($entry in $processes) {
                    if ($tree.ContainsKey($entry.ParentProcessId) -and -not $tree.ContainsKey($entry.ProcessId) -and
                        $entry.CreationDate -ge $tree[$entry.ParentProcessId]) {
                        $tree[$entry.ProcessId] = $entry.CreationDate
                        $added = $true
                    }
                }
            } while ($added)
            foreach ($entry in $processes | Where-Object { $_.Name -in @('chrome.exe','node.exe') -and $tree.ContainsKey($_.ProcessId) }) {
                $process = Get-Process -Id $entry.ProcessId -ErrorAction SilentlyContinue
                if ((Same-Process $process $entry.CreationDate) -and
                    $selected.Add("$($entry.ProcessId):$($entry.CreationDate.Ticks)")) {
                    try {
                        $process.PriorityClass = 'AboveNormal'
                        Record 'web-priority' @{id=$process.Id;image=$process.ProcessName;priority="$($process.PriorityClass)"}
                    } catch {
                        if (Same-Process $process $entry.CreationDate) { throw }
                    }
                }
            }
        }
        Start-Sleep -Milliseconds 200
        $release.Refresh()
    }
    # Headless, deployment, and the later Android acceptance own their own bounded work.
    $release.WaitForExit()
    Record 'release-exit' $release.ExitCode
    if ($release.ExitCode -eq 0 -and -not $observationsDone) { throw 'Incomplete local isolation observations' }
    exit $release.ExitCode
} catch {
    Record-Failure 'phase-supervisor-failure' $_.Exception.Message
    if (-not $observationsDone -and -not $release.HasExited) {
        try {
            $taskkill = Join-Path ([Environment]::SystemDirectory) 'taskkill.exe'
            $stopped = & $python -B $bounded 15 $taskkill /pid $release.Id /t /f 2>&1
            if ($LASTEXITCODE) { Record-Failure 'release-stop-failure' ($stopped -join ' ') }
            if (-not $release.WaitForExit(15000)) { throw 'Release process did not exit after stop' }
        } catch {
            Record-Failure 'release-stop-failure' $_.Exception.Message
        }
    }
    throw
} finally {
    if ($paused) {
        try { Emu 'resume' 'virtual device is running' }
        catch {
            Record-Failure 'avd-resume-failure' $_.Exception.Message
            Write-Warning $_.Exception.Message
        }
    }
}
