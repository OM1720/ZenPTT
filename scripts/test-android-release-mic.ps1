param(
    [Parameter(Mandatory)][string]$CandidateRecord,
    [Parameter(Mandatory)][string]$AndroidSettings,
    [Parameter(Mandatory)][string]$OutputDirectory,
    [string]$UpgradeFromRecord,
    [switch]$InitialRelease,
    [string]$StandSsh,
    [string]$StandHostKey,
    [ValidatePattern('^emulator-[0-9]+$')][string]$Serial = 'emulator-5588'
)

if ($InitialRelease -and $UpgradeFromRecord) { throw 'Choose initial installation or upgrade acceptance' }
if (($InitialRelease -or $UpgradeFromRecord) -and (-not $StandSsh -or -not $StandHostKey)) {
    throw 'Stand diagnostics require a verified SSH target and host key'
}
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv/Scripts/python.exe'
$bounded = Join-Path $PSScriptRoot 'run-bounded.py'
$recordPath = (Resolve-Path -LiteralPath $CandidateRecord).Path
$settings = Get-Content -LiteralPath $AndroidSettings -Raw | ConvertFrom-Json
$adb = (Resolve-Path -LiteralPath $settings.adb).Path
$sdk = (Resolve-Path -LiteralPath $settings.'android-sdk').Path
$emulator = Join-Path $sdk 'emulator/emulator.exe'
$avd = 'zenptt-local-api37-qpr2'
$port = [int]$Serial.Substring(9)
$ports = @($port, ($port + 1), 8560)
if ($port -lt 5554 -or $port -gt 5682 -or $port % 2) { throw 'Expected an even emulator console port from 5554 to 5682' }
$outputPath = [IO.Path]::GetFullPath($OutputDirectory)
New-Item -ItemType Directory -Path $outputPath -ErrorAction Stop | Out-Null
$result = [ordered]@{ status = 'failed'; serial = $Serial; avd = $avd; candidate = $recordPath }
$launcher = $null
$guestPid = $null
$registration = $null
$wasmStream = $null
$priorFrequency = $env:QEMU_AUDIO_DAC_FIXED_FREQ

function AdbCommand([string[]]$Arguments, [int]$Timeout = 12) {
    $lines = & $python -B $bounded $Timeout $adb -s $Serial @Arguments 2>&1
    if ($LASTEXITCODE) { throw "ADB command failed ($LASTEXITCODE): $($Arguments -join ' '): $($lines -join ' ')" }
    return ($lines -join "`n").Trim()
}

function ListeningPorts {
    return [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners().Port |
        Where-Object { $_ -in $ports }
}

function OwnedGuest {
    $children = @(Get-CimInstance Win32_Process -Filter "ParentProcessId=$($launcher.Id)" | Where-Object {
        $_.Name -match '^qemu-system-x86_64[-a-z0-9]*\.exe$' -and
        $_.CommandLine -match "\b$avd\b" -and $_.CommandLine -match "\b$port\b" -and
        $_.CommandLine.TrimStart('"').StartsWith("$sdk\emulator\", [StringComparison]::OrdinalIgnoreCase)
    })
    if ($children.Count -gt 1) { throw 'Ambiguous emulator guest ownership' }
    return $children | Select-Object -First 1
}

try {
    $candidate = Get-Content -LiteralPath $recordPath -Raw | ConvertFrom-Json -AsHashtable
    if ($candidate.kind -ne 'candidate' -or $candidate.schema -ne 1) { throw 'Expected a hosting candidate record' }
    $candidateDir = Split-Path -Parent $recordPath
    $package = (Resolve-Path -LiteralPath (Join-Path $root $candidate.directory)).Path
    if ($package -ne (Join-Path $candidateDir 'package')) { throw 'Candidate package directory differs' }
    $expected = @('install-update.sh', 'server.env', 'zenptt-server.zip', 'zenptt.apk')
    if ((Compare-Object $expected @($candidate.files.Keys)) -or
        (Compare-Object $expected @(Get-ChildItem -LiteralPath $package -Force -Name))) { throw 'Expected four hosting files' }
    foreach ($file in $expected) {
        if ((Get-FileHash -LiteralPath (Join-Path $package $file)).Hash -ine $candidate.files[$file]) {
            throw "Candidate file differs: $file"
        }
    }
    $apk = Join-Path $package 'zenptt.apk'
    $provenance = (Resolve-Path -LiteralPath (Join-Path $root $candidate.provenance)).Path
    if ($provenance -ne (Join-Path $candidateDir 'android-apks.json') -or
        (Get-FileHash -LiteralPath $provenance).Hash -ine $candidate.provenance_sha256) { throw 'APK provenance differs' }
    $app = (Get-Content -LiteralPath $provenance -Raw | ConvertFrom-Json).artifacts.application
    if ($app.package -cne 'app.zenptt' -or $app.sha256 -ine $candidate.files['zenptt.apk'] -or
        $candidate.release.sha256 -ine $app.sha256 -or $candidate.release.version_code -ne $app.version_code) {
        throw 'Candidate release identity differs'
    }
    $signature = & $python -B $bounded 30 (Join-Path $sdk 'build-tools/35.0.0/apksigner.bat') verify --print-certs $apk
    $signers = @($signature | Select-String '^Signer #\d+ certificate SHA-256 digest: ([0-9a-f]{64})$')
    if ($LASTEXITCODE -or $signers.Count -ne 1 -or $signers[0].Matches[0].Groups[1].Value -ine $app.certificate_sha256) {
        throw 'APK signing certificate differs from provenance'
    }
    $domainLine = Get-Content -LiteralPath (Join-Path $package 'server.env') -TotalCount 1
    if ($domainLine -notmatch '^ZENPTT_DOMAIN=([a-zA-Z0-9][a-zA-Z0-9.-]*)$') { throw 'Invalid candidate domain' }
    $url = "wss://$($Matches[1])/ws"
    $archive = [IO.Compression.ZipFile]::OpenRead((Join-Path $package 'zenptt-server.zip'))
    try {
        $modules = @($archive.Entries | Where-Object FullName -Match '^web/dist/assets/opus-[^/]+\.wasm$')
        if ($modules.Count -ne 1) { throw 'Expected one packaged Opus WASM' }
        $wasm = Join-Path $outputPath 'opus.wasm'
        # Node opens this file by path. The OS removes it when the owning handles close.
        $wasmStream = [IO.FileStream]::new($wasm, [IO.FileMode]::CreateNew, [IO.FileAccess]::ReadWrite,
            ([IO.FileShare]::Read -bor [IO.FileShare]::Delete), 4096, [IO.FileOptions]::DeleteOnClose)
        $source = $modules[0].Open()
        try { $source.CopyTo($wasmStream) } finally { $source.Dispose() }
        $wasmStream.Position = 0
        $result.wasm_sha256 = (Get-FileHash -InputStream $wasmStream).Hash.ToLowerInvariant()
    } finally { $archive.Dispose() }
    $result.apk_sha256 = $app.sha256
    $result.candidate_sha256 = (Get-FileHash -LiteralPath $recordPath).Hash.ToLowerInvariant()
    $result.endpoint = $url
    $result.mode = if ($UpgradeFromRecord) { 'upgrade-and-voice' } elseif ($InitialRelease) { 'install-and-voice' } else { 'microphone' }
    $initialApk = $apk
    if ($UpgradeFromRecord) {
        $baseline = Get-Content -LiteralPath $UpgradeFromRecord -Raw | ConvertFrom-Json
        $result.baseline_version_code = [int]$baseline.version_code
        $result.baseline_sha256 = $baseline.delivery.files.'zenptt.apk'
        if ($result.baseline_version_code -le 0 -or $result.baseline_version_code -ge $app.version_code) {
            throw 'The upgrade baseline must be an earlier accepted release'
        }
        $initialApk = Join-Path $root "server/releases/zenptt-$($result.baseline_version_code).apk"
        if ((Get-FileHash -LiteralPath $initialApk).Hash -ine $result.baseline_sha256) { throw 'Baseline APK differs from its accepted record' }
        $signature = & $python -B $bounded 30 (Join-Path $sdk 'build-tools/35.0.0/apksigner.bat') verify --print-certs $initialApk
        $signers = @($signature | Select-String '^Signer #\d+ certificate SHA-256 digest: ([0-9a-f]{64})$')
        if ($LASTEXITCODE -or $signers.Count -ne 1 -or $signers[0].Matches[0].Groups[1].Value -ine $app.certificate_sha256) {
            throw 'Baseline and candidate signing certificates differ'
        }
    }
    $devices = & $python -B $bounded 12 $adb devices
    if ($LASTEXITCODE -or ($devices -match "^$Serial\s") -or @(ListeningPorts).Count) { throw 'Emulator endpoints are occupied or unavailable' }
    if (Get-CimInstance Win32_Process -Filter "Name='emulator.exe' OR Name LIKE 'qemu-system-%'" | Where-Object {
        $_.CommandLine -match "(?:-avd\s+`"?|@)$avd(?:\s|`"|$)"
    }) { throw 'The acceptance AVD is already in use' }
    $env:QEMU_AUDIO_DAC_FIXED_FREQ = '48000'
    $kernel = 'androidboot.audio.tinyalsa.simulate_input=true virtio_snd.pcm_buffer_ms=1200 virtio_snd.pcm_period_ms_max=600 virtio_snd.pcm_period_ms_min=272'
    $arguments = "-avd $avd -port $port -lowram -memory 3072 -read-only -no-snapshot -grpc 8560 -grpc-use-token -gpu host -audio none -no-window -qemu -append `"$kernel`""
    $launcher = Start-Process -FilePath $emulator -ArgumentList $arguments -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $outputPath 'emulator.stdout.log') -RedirectStandardError (Join-Path $outputPath 'emulator.stderr.log')
    $result.launcher_pid = $launcher.Id
    $deadline = [DateTime]::UtcNow.AddSeconds(150)
    do {
        $guest = OwnedGuest
        if ($guest) {
            $guestPid = $guest.ProcessId
            $registration = Join-Path $env:LOCALAPPDATA "Temp/avd/running/pid_$guestPid.ini"
            if (Test-Path -LiteralPath $registration) {
                $fields = Get-Content -LiteralPath $registration
                if ($fields -ccontains "port.serial=$port" -and $fields -ccontains "avd.name=$avd") {
                    try { if ((AdbCommand @('shell','getprop','sys.boot_completed') 5) -eq '1') { break } } catch {}
                }
            }
        }
        if ($launcher.HasExited -and -not $guest) { throw 'The owned emulator exited before boot' }
        Start-Sleep -Seconds 1
    } while ([DateTime]::UtcNow -lt $deadline)
    if ([DateTime]::UtcNow -ge $deadline -or -not $guestPid) { throw 'Timed out booting the owned acceptance AVD' }
    $result.guest_pid = $guestPid
    if ((AdbCommand @('emu','avd','name')).Split("`n")[0].Trim() -cne $avd) { throw 'ADB reached a different AVD' }
    $null = AdbCommand @('shell','input','keyevent','KEYCODE_WAKEUP')
    $null = AdbCommand @('shell','wm','dismiss-keyguard')
    $deadline = [DateTime]::UtcNow.AddSeconds(35)
    while ((AdbCommand @('shell','am','get-started-user-state','0')) -ne 'RUNNING_UNLOCKED') {
        if ([DateTime]::UtcNow -ge $deadline) { throw 'Guest user did not unlock after boot' }
        Start-Sleep -Seconds 1
    }
    $result.simulated_input = AdbCommand @('shell','getprop','ro.boot.audio.tinyalsa.simulate_input')
    if ($result.simulated_input -cne 'true') { throw 'Simulated microphone boot property is missing' }
    # This read-only instance discards its temporary package data on shutdown.
    # Start with a clean install even if the timing AVD has a newer debug APK.
    if ((AdbCommand @('shell','pm','list','packages','app.zenptt')) -split "\n" -ccontains 'package:app.zenptt') {
        $null = AdbCommand @('uninstall','app.zenptt') 60
    }
    $null = AdbCommand @('install',$initialApk) 90
    $null = AdbCommand @('shell','svc','power','stayon','true')
    $extra = @()
    if ($InitialRelease) {
        $extra = @('--initial-release', '--android-settings', (Resolve-Path -LiteralPath $AndroidSettings).Path, '--registration', $registration)
    }
    if ($UpgradeFromRecord) {
        $extra = @('--baseline-sha', $result.baseline_sha256, '--baseline-code', $result.baseline_version_code,
            '--release-code', $app.version_code, '--release-name', $candidate.release.version_name,
            '--android-settings', (Resolve-Path -LiteralPath $AndroidSettings).Path, '--registration', $registration)
    }
    if ($InitialRelease -or $UpgradeFromRecord) {
        $extra += @('--stand-ssh', $StandSsh, '--stand-host-key', $StandHostKey)
    }
    & $python -B $bounded 390 $python -B (Join-Path $PSScriptRoot 'test-android-release-mic.py') `
        --adb $adb --serial $Serial --apk $apk --url $url --wasm $wasm --output (Join-Path $outputPath 'probe') @extra
    if ($LASTEXITCODE) { throw "Android verification failed ($LASTEXITCODE)" }
    $result.probe_sha256 = (Get-FileHash -LiteralPath (Join-Path $outputPath 'probe/result.json')).Hash.ToLowerInvariant()
    $result.status = 'passed'
} catch {
    $result.error = $_.Exception.Message
    throw
} finally {
    $env:QEMU_AUDIO_DAC_FIXED_FREQ = $priorFrequency
    try {
        if ($launcher) {
            $guest = OwnedGuest
            if ($guest) {
                $guestPid = $guest.ProcessId
                $registration = Join-Path $env:LOCALAPPDATA "Temp/avd/running/pid_$guestPid.ini"
                if (Test-Path -LiteralPath $registration) {
                    $fields = Get-Content -LiteralPath $registration
                    if ($fields -ccontains "port.serial=$port" -and $fields -ccontains "avd.name=$avd") {
                        try { $null = AdbCommand @('emu','kill') 10 } catch {}
                    }
                }
                if (-not $launcher.WaitForExit(20000)) {
                    $guest = OwnedGuest
                    if ($guest -and $guest.ProcessId -eq $guestPid) { Stop-Process -Id $guestPid -Force -ErrorAction Stop }
                }
            }
            if (-not $launcher.HasExited) { $launcher.Kill() }
            if (-not $launcher.WaitForExit(10000)) { throw 'Emulator launcher did not exit' }
            $deadline = [DateTime]::UtcNow.AddSeconds(15)
            do {
                $devices = & $python -B $bounded 5 $adb devices
                if (-not $LASTEXITCODE -and -not ($devices -match "^$Serial\s") -and -not @(ListeningPorts).Count -and
                    -not (OwnedGuest) -and (-not $registration -or -not (Test-Path -LiteralPath $registration))) { break }
                Start-Sleep -Milliseconds 250
            } while ([DateTime]::UtcNow -lt $deadline)
            if ([DateTime]::UtcNow -ge $deadline) { throw 'Emulator teardown did not complete' }
            $result.cleaned = $true
        }
    } catch {
        $result.cleanup_error = $_.Exception.Message
        $result.status = 'failed'
        throw
    } finally {
        try {
            if ($wasmStream) { $wasmStream.Dispose() }
        } finally {
            $result | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $outputPath 'result.json') -Encoding utf8
        }
    }
}
