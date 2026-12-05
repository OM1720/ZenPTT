# Exercise the real report validator without an emulator, Gradle, or wall-clock checks.
$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$publicRoot = $repoRoot
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    (Join-Path $repoRoot "scripts/test-android-instrumentation.ps1"), [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw "Instrumentation gate does not parse" }
$function = $ast.Find({ param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq "Assert-InstrumentationReports"
}, $true)
. ([scriptblock]::Create($function.Extent.Text))
$phases = $ast.Find({ param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq "Invoke-InstrumentationPhases"
}, $true)
. ([scriptblock]::Create($phases.Extent.Text))
$deviceGate = $ast.Find({ param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq "Assert-AndroidTestDevice"
}, $true)
. ([scriptblock]::Create($deviceGate.Extent.Text))
$directory = Join-Path $repoRoot ("acceptance/artifacts/zenptt-instrumentation-fixtures-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $directory -Force | Out-Null
try {
    foreach ($case in @(
        @{ Name="complete"; Xml='<testsuite><testcase classname="permission" name="flow" /></testsuite>'; Accept=$true },
        @{ Name="missing"; Xml=$null; Accept=$false },
        @{ Name="empty"; Xml='<testsuite />'; Accept=$false },
        @{ Name="skipped"; Xml='<testsuite><testcase classname="permission" name="flow"><skipped /></testcase></testsuite>'; Accept=$false },
        @{ Name="failed"; Xml='<testsuite><testcase classname="permission" name="flow"><failure /></testcase></testsuite>'; Accept=$false },
        @{ Name="partial"; Xml='<testsuite tests="2"><testcase classname="permission" name="flow" /></testsuite>'; Accept=$false },
        @{ Name="skipped-summary"; Xml='<testsuite skipped="1"><testcase classname="permission" name="flow" /></testsuite>'; Accept=$false },
        @{ Name="wrong-class"; Xml='<testsuite><testcase classname="other" name="flow" /></testsuite>'; Accept=$false }
    )) {
        $report = Join-Path $directory "TEST-fixture.xml"
        if ($null -ne $case.Xml) { Set-Content -LiteralPath $report -Value $case.Xml }
        elseif (Test-Path -LiteralPath $report) { Remove-Item -LiteralPath $report }
        $passed = $true
        try { Assert-InstrumentationReports $directory "permission" } catch { $passed = $false }
        if ($passed -ne $case.Accept) { throw "Wrong instrumentation admission: $($case.Name)" }
        Write-Output "Instrumentation gate regression passed: $($case.Name)"
    }
    $androidRoot = Join-Path $directory "android"
    New-Item -ItemType Directory -Path $androidRoot | Out-Null
    $gradle = Join-Path $directory "fake-gradle.ps1"
    $adb = Join-Path $directory "fake-adb.ps1"
    @'
$global:LASTEXITCODE = 0
if ($args -notcontains ':app:connectedDebugAndroidTest') { return }
$phase = if (($args -join ' ') -match 'notClass=') { 'remaining' } else { 'permission' }
if ($phase -eq 'remaining' -and $args -notcontains "-Pandroid.testInstrumentationRunnerArguments.notClass=app.zenptt.MicrophonePermissionFlowTest,app.zenptt.DiagnosticsSnapshotTest") { throw "Excluded classes escaped the local selection" }
Add-Content -LiteralPath $env:ZENPTT_FIXTURE_CALLS -Value $phase
if ($env:ZENPTT_FIXTURE_MODE -eq 'missing-remaining' -and $phase -eq 'remaining') { return }
$class = if ($phase -eq 'permission' -or $env:ZENPTT_FIXTURE_MODE -eq 'wrong-remaining') {
    'app.zenptt.MicrophonePermissionFlowTest'
} else { 'app.zenptt.NormalChannelEndToEndTest' }
$name = if ($phase -eq 'permission') { 'permissionFlow' } else { 'normalFlow' }
New-Item -ItemType Directory -Path $env:ZENPTT_FIXTURE_RESULTS -Force | Out-Null
Set-Content -LiteralPath (Join-Path $env:ZENPTT_FIXTURE_RESULTS 'TEST-result.xml') `
    -Value "<testsuite tests=`"1`"><testcase classname=`"$class`" name=`"$name`" /></testsuite>"
if ($env:ZENPTT_FIXTURE_MODE -eq 'failed-permission' -and $phase -eq 'permission') { $global:LASTEXITCODE = 9 }
'@ | Set-Content -LiteralPath $gradle
    @'
$global:LASTEXITCODE = 0
if ($args[0] -eq 'devices') { $env:ZENPTT_FIXTURE_DEVICES -split ',' }
if ($args -contains 'getprop') { $env:ZENPTT_FIXTURE_DEVICE_API }
'@ | Set-Content -LiteralPath $adb
    'zenptt.android.testApi=37.2' | Set-Content -LiteralPath (Join-Path $androidRoot 'gradle.properties')
    foreach ($case in @(
        @{ Devices="emulator-5554 device"; Sdk="37.2"; Accept=$true },
        @{ Devices="emulator-5554 device"; Sdk="37.0"; Accept=$false },
        @{ Devices="emulator-5554 device"; Sdk="35.0"; Accept=$false },
        @{ Devices="emulator-5554 device,emulator-5556 device"; Sdk="37.2"; Accept=$false },
        @{ Devices="emulator-5554 offline"; Sdk="37.2"; Accept=$false },
        @{ Devices="physical-serial device"; Sdk="37.2"; Accept=$false }
    )) {
        $env:ZENPTT_FIXTURE_DEVICES = $case.Devices
        $env:ZENPTT_FIXTURE_DEVICE_API = $case.Sdk
        $passed = $true
        try { Assert-AndroidTestDevice } catch { $passed = $false }
        if ($passed -ne $case.Accept) { throw "Wrong Android device admission: $($case.Devices) on $($case.Sdk)" }
    }
    $repoRoot = $directory
    $permissionClass = "app.zenptt.MicrophonePermissionFlowTest"
    $GradleArguments = @("--console=plain")
    $ServerAddress = "ws://fixture"
    $env:ZENPTT_FIXTURE_DEVICES = "emulator-5554 device"
    $env:ZENPTT_FIXTURE_DEVICE_API = "37.2"
    foreach ($case in @(
        @{ Name="complete-phases"; Accept=$true; Calls="permission,remaining" },
        @{ Name="missing-remaining"; Accept=$false; Calls="permission,remaining" },
        @{ Name="wrong-remaining"; Accept=$false; Calls="permission,remaining" },
        @{ Name="failed-permission"; Accept=$false; Calls="permission" }
    )) {
        $ResultsDirectory = Join-Path $directory ($case.Name + "-results")
        $env:ZENPTT_FIXTURE_RESULTS = $ResultsDirectory
        $env:ZENPTT_FIXTURE_CALLS = Join-Path $directory ($case.Name + "-calls.txt")
        $env:ZENPTT_FIXTURE_MODE = $case.Name
        New-Item -ItemType Directory -Path $ResultsDirectory | Out-Null
        Set-Content -LiteralPath (Join-Path $ResultsDirectory "TEST-stale.xml") `
            -Value '<testsuite tests="1"><testcase classname="app.zenptt.MicrophonePermissionFlowTest" name="permissionFlow" /></testsuite>'
        $stale = Get-FileHash -LiteralPath (Join-Path $ResultsDirectory "TEST-stale.xml")
        $runRoot = Join-Path $directory "acceptance/artifacts/android-instrumentation"
        $before = @(Get-ChildItem -LiteralPath $runRoot -Directory -ErrorAction SilentlyContinue | ForEach-Object Name)
        $passed = $true
        try { Invoke-InstrumentationPhases } catch { $passed = $false; $failure = $_ | Out-String }
        if ($passed -ne $case.Accept) { throw "Wrong phase admission: $($case.Name): $failure" }
        $calls = @(Get-Content -LiteralPath $env:ZENPTT_FIXTURE_CALLS)
        if (($calls -join ',') -ne $case.Calls) { throw "Wrong phase execution: $($case.Name)" }
        $runs = @(Get-ChildItem -LiteralPath $runRoot -Directory | Where-Object Name -NotIn $before)
        if ($runs.Count -ne 1) { throw "Wrong evidence run count: $($case.Name)" }
        $run = $runs[0]
        if ((Get-FileHash -LiteralPath $stale.Path).Hash -ne $stale.Hash) { throw "Prior results changed" }
        $record = Get-Content -LiteralPath (Join-Path $run.FullName "result.json") -Raw | ConvertFrom-Json
        if ($record.cleanup_status -ne 'complete' -or ($record.status -eq 'passed') -ne $case.Accept) {
            throw "Wrong instrumentation result: $($case.Name)"
        }
        if ($case.Accept) {
            if (@(Get-ChildItem -LiteralPath $run.FullName -Force).Name -ne 'result.json') {
                throw "Successful instrumentation left intermediate output"
            }
            Write-Output "Instrumentation gate regression passed: $($case.Name)"
            continue
        }
        if (-not (Test-Path -LiteralPath (Join-Path $run.FullName "permission/reports/TEST-result.xml"))) {
            throw "Permission evidence missing: $($case.Name)"
        }
        if (-not (Test-Path -LiteralPath (Join-Path $run.FullName "permission/gradle.log"))) {
            throw "Permission command output missing: $($case.Name)"
        }
        if ($case.Name -ne "failed-permission" -and
            -not (Test-Path -LiteralPath (Join-Path $run.FullName "remaining/gradle.log"))) {
            throw "Remaining command output missing: $($case.Name)"
        }
        Write-Output "Instrumentation gate regression passed: $($case.Name)"
    }
    Write-Output "Android instrumentation admission: report, device and phase fixtures passed"
} finally {
    $resolved = [IO.Path]::GetFullPath($directory)
    $allowed = [IO.Path]::GetFullPath((Join-Path $publicRoot "acceptance/artifacts")).TrimEnd([IO.Path]::DirectorySeparatorChar) + [IO.Path]::DirectorySeparatorChar
    if (-not $resolved.StartsWith($allowed, [StringComparison]::OrdinalIgnoreCase) -or
        -not [IO.Path]::GetFileName($resolved).StartsWith("zenptt-instrumentation-fixtures-")) { throw "Unexpected fixture cleanup path" }
    Remove-Item -LiteralPath $resolved -Recurse -Force
}
exit 0
