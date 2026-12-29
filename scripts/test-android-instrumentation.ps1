param(
    [string[]]$GradleArguments = @("--console=plain"),
    [string]$ServerAddress = "ws://10.0.2.2:8080",
    [string]$ResultsDirectory,
    [string]$EvidenceDirectory
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$androidRoot = Join-Path $repoRoot "android"
if (-not $ResultsDirectory) { $ResultsDirectory = Join-Path $androidRoot "app/build/outputs/androidTest-results/connected/debug" }
$gradle = Join-Path $androidRoot $(if ($IsWindows) { "gradlew.bat" } else { "gradlew" })
$adb = Join-Path $env:ANDROID_HOME $(if ($IsWindows) { "platform-tools/adb.exe" } else { "platform-tools/adb" })
$permissionClass = "app.zenptt.MicrophonePermissionFlowTest"

function Assert-AndroidTestDevice {
    $sdkLine = Get-Content -LiteralPath (Join-Path $androidRoot "gradle.properties") |
        Where-Object { $_ -match '^zenptt\.android\.testApi=\d+\.\d+$' }
    if (@($sdkLine).Count -ne 1) { throw "Android test API is missing or ambiguous" }
    $major, $minor = ($sdkLine -split '=', 2)[1] -split '\.'
    $devices = @(& $adb devices | Where-Object { $_ -match '\sdevice$' })
    if ($LASTEXITCODE -ne 0 -or $devices.Count -ne 1) {
        throw "Start exactly one Android $major.$minor test emulator"
    }
    if ($devices[0] -notmatch '^emulator-\d+\s+device$') {
        throw "Connected instrumentation requires an isolated test emulator"
    }
    $actual = (& $adb shell getprop ro.build.version.sdk_full | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or $actual -ne "$major.$minor") {
        throw "Android test API $major.$minor is required. Device reported SDK_FULL '$actual'."
    }
}

function Assert-InstrumentationReports([string]$Directory, [string]$ExpectedClass = "", [string[]]$ExcludedClasses = @()) {
    $reports = @(Get-ChildItem -LiteralPath $Directory -Filter "TEST-*.xml" -File -Recurse -ErrorAction Stop)
    if (-not $reports.Count) { throw "Instrumentation reports are missing" }
    $cases = @(foreach ($report in $reports) {
        [xml]$xml = Get-Content -LiteralPath $report.FullName -Raw
        if ($xml.SelectNodes('//skipped|//failure|//error').Count) { throw "Instrumentation contains unsuccessful cases" }
        foreach ($suite in $xml.SelectNodes('//testsuite|//testsuites')) {
            foreach ($field in @("failures", "errors", "skipped")) {
                $count = $suite.GetAttribute($field)
                if ($count -and [int]$count -ne 0) { throw "Instrumentation reports $field" }
            }
            $count = $suite.GetAttribute("tests")
            if ($count -and [int]$count -ne $suite.SelectNodes('.//testcase').Count) {
                throw "Instrumentation case collection is incomplete"
            }
        }
        $xml.SelectNodes('//testcase')
    })
    if (-not $cases.Count) { throw "Instrumentation executed no cases" }
    if ($ExpectedClass -and ($cases.Count -ne 1 -or $cases[0].classname -cne $ExpectedClass)) {
        throw "Permission-flow test inventory differs"
    }
    foreach ($case in $cases) {
        if (-not $case.classname -or -not $case.name -or $case.classname -cin $ExcludedClasses -or
            "$($case.classname)#$($case.name)" -cin $ExcludedClasses) {
            throw "Instrumentation test inventory differs"
        }
    }
}

function Invoke-InstrumentationPhases {
    $runId = [guid]::NewGuid().ToString('N')
    $runDirectory = if ($EvidenceDirectory) { [IO.Path]::GetFullPath($EvidenceDirectory) } else {
        Join-Path $repoRoot "acceptance/artifacts/android-instrumentation/$runId"
    }
    $resultsPath = [IO.Path]::GetFullPath($ResultsDirectory)
    $runPath = [IO.Path]::GetFullPath($runDirectory)
    if ($runPath -eq $resultsPath -or
        $runPath.StartsWith($resultsPath.TrimEnd([IO.Path]::DirectorySeparatorChar) + [IO.Path]::DirectorySeparatorChar,
            [StringComparison]::OrdinalIgnoreCase)) { throw "Evidence directory cannot be inside instrumentation results" }
    New-Item -ItemType Directory -Path $runDirectory -ErrorAction Stop | Out-Null
    $previousResults = Join-Path $runDirectory "prior-reports"
    $result = [ordered]@{
        run_id = $runId; started_at = [DateTime]::UtcNow.ToString("o"); build_id = $null
        checks = @(); primary_error = $null; cleanup_errors = @()
    }
    $failure = $null
    $movedPrevious = $false

    function Run-Phase([string]$Name, [string[]]$Selection, [string]$ExpectedClass = "", [string[]]$ExcludedClasses = @()) {
        $phaseDirectory = Join-Path $runDirectory $Name
        New-Item -ItemType Directory -Path $phaseDirectory | Out-Null
        if (Test-Path -LiteralPath $resultsPath) { throw "Instrumentation report location unexpectedly occupied" }
        $log = Join-Path $phaseDirectory "gradle.log"
        New-Item -ItemType File -Path $log | Out-Null
        try {
            & $gradle @GradleArguments :app:connectedDebugAndroidTest `
                "-Pandroid.testInstrumentationRunnerArguments.serverAddress=$ServerAddress" @Selection `
                2>&1 | Tee-Object -FilePath $log
            $code = $LASTEXITCODE
        } finally {
            if (Test-Path -LiteralPath $resultsPath) {
                Move-Item -LiteralPath $resultsPath -Destination (Join-Path $phaseDirectory "reports")
            }
        }
        if ($code -ne 0) { throw "Android instrumentation $Name phase failed (exit $code); evidence: $phaseDirectory" }
        Assert-InstrumentationReports (Join-Path $phaseDirectory "reports") $ExpectedClass $ExcludedClasses
        $result.checks += $Name
    }

    Push-Location $androidRoot
    try {
        Assert-AndroidTestDevice
        $head = & git -C $repoRoot rev-parse --verify --quiet HEAD
        if ($LASTEXITCODE -eq 0) { $result.build_id = $head }
        elseif ($LASTEXITCODE -ne 1) { throw "Unable to identify local Git checkout" }
        if (Test-Path -LiteralPath $resultsPath) {
            Move-Item -LiteralPath $resultsPath -Destination $previousResults
            $movedPrevious = $true
        }
        & $gradle @GradleArguments :app:installDebug :app:installDebugAndroidTest
        if ($LASTEXITCODE -ne 0) { throw "Instrumentation installation failed" }
        & $adb shell pm revoke app.zenptt android.permission.RECORD_AUDIO
        if ($LASTEXITCODE -ne 0) { throw "Unable to prepare microphone denial" }
        & $adb shell pm revoke app.zenptt android.permission.BLUETOOTH_CONNECT
        if ($LASTEXITCODE -ne 0) { throw "Unable to prepare phone-mode permission state" }
        Run-Phase "permission" @("-Pandroid.testInstrumentationRunnerArguments.class=$permissionClass") $permissionClass
        $excluded = @($permissionClass, "app.zenptt.DiagnosticsSnapshotTest")
        Run-Phase "remaining" @("-Pandroid.testInstrumentationRunnerArguments.notClass=$($excluded -join ',')") "" $excluded
    } catch {
        $failure = $_
        $result.primary_error = $_.Exception.ToString()
    } finally {
        try {
            if ($movedPrevious) {
                if (Test-Path -LiteralPath $resultsPath) { throw "Instrumentation results path occupied during restoration" }
                Move-Item -LiteralPath $previousResults -Destination $resultsPath
            }
        } catch { $result.cleanup_errors += $_.Exception.Message }
        if (-not $failure -and -not $result.cleanup_errors.Count -and -not $EvidenceDirectory) {
            try {
                foreach ($phase in @("permission", "remaining")) {
                    $phasePath = [IO.Path]::GetFullPath((Join-Path $runPath $phase))
                    if ([IO.Path]::GetDirectoryName($phasePath) -ne $runPath) { throw "Invalid phase cleanup path" }
                    Remove-Item -LiteralPath $phasePath -Recurse -Force
                }
            } catch { $result.cleanup_errors += $_.Exception.Message }
        }
        $result.status = if ($failure -or $result.cleanup_errors.Count) { "failed" } else { "passed" }
        $result.cleanup_status = if ($result.cleanup_errors.Count) { "failed" } else { "complete" }
        $result.finished_at = [DateTime]::UtcNow.ToString("o")
        try {
            $temporary = Join-Path $runDirectory ".result.tmp"
            $result | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $temporary
            [IO.File]::Move($temporary, (Join-Path $runDirectory "result.json"), $true)
        } finally { Pop-Location }
    }
    if ($failure) { throw $failure }
    if ($result.status -ne 'passed') { throw "Instrumentation cleanup failed. See $runDirectory" }
}

Invoke-InstrumentationPhases
