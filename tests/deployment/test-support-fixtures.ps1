param()

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "../..")).Path
$testScript = Join-Path $PSScriptRoot "test-support-bundle.ps1"
$ArchiveDirectory = Join-Path ([System.IO.Path]::GetTempPath()) ("zenptt-support-fixtures-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $ArchiveDirectory | Out-Null
try {
    $fixture = Join-Path $ArchiveDirectory "collect-support.sh"
    [System.IO.File]::WriteAllText($fixture,
        [System.IO.File]::ReadAllText((Join-Path $PSScriptRoot "fixtures/collect-support.sh")).Replace("`r`n", "`n"),
        [System.Text.UTF8Encoding]::new($false))
    & (Get-Command docker -CommandType Application | Select-Object -First 1).Source run --rm `
        -v "${repoRoot}/scripts/collect-logs.sh:/source/collect-logs.sh:ro" `
        -v "${fixture}:/fixture.sh:ro" `
        -v "${ArchiveDirectory}:/results" `
        ubuntu:24.04@sha256:4fbb8e6a8395de5a7550b33509421a2bafbc0aab6c06ba2cef9ebffbc7092d90 `
        bash /fixture.sh
    if ($LASTEXITCODE -ne 0) { throw "Controlled support collector fixtures failed" }
    $fixtureArchive = $null

    # Substitute only the live collection step. Run the real release archive validator.
    function docker {
        $mounts = @($args | Where-Object { $_ -is [string] -and $_.EndsWith(":/deployment") })
        if ($args[0] -ne "run" -or $mounts.Count -ne 1) { throw "Unexpected Docker call" }
        $mount = $mounts[0]
        $destination = [System.IO.Path]::GetFullPath($mount.Substring(0, $mount.Length - ":/deployment".Length))
        $temporaryRoot = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath())
        if (-not $destination.StartsWith($temporaryRoot, [StringComparison]::OrdinalIgnoreCase) -or
            -not [System.IO.Path]::GetFileName($destination).StartsWith("zenptt-support-test-")) {
            throw "Unexpected support fixture destination"
        }
        $support = Join-Path $destination "support"
        New-Item -ItemType Directory -Path $support | Out-Null
        Copy-Item -LiteralPath $fixtureArchive -Destination (Join-Path $support "zenptt-support-latest.tar.gz")
        $global:LASTEXITCODE = 0
    }

    foreach ($case in @(
        @{ Name = "stable"; Error = $null },
        @{ Name = "copy-failure"; Error = "Support bundle diagnostic collection is incomplete" },
        @{ Name = "disappearing"; Error = "Support bundle diagnostic collection is incomplete" },
        @{ Name = "inventory-failure"; Error = "Support bundle diagnostic collection is incomplete" },
        @{ Name = "sort-failure"; Error = "Support bundle diagnostic collection is incomplete" },
        @{ Name = "wrong-size"; Error = "Support bundle inventory does not match collected reports: diagnostics-before.txt" }
    )) {
        $fixtureArchive = Join-Path $ArchiveDirectory ($case.Name + ".tar.gz")
        $caught = $null
        try { & $testScript } catch { $caught = $_.Exception.Message }
        if ($caught -cne $case.Error) {
            throw "Unexpected result for $($case.Name): $caught"
        }
        Write-Output "$($case.Name): expected release validation result"
    }
    Write-Output "All support release validator fixtures passed"
} finally {
    $resolved = [IO.Path]::GetFullPath($ArchiveDirectory)
    $allowed = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd([IO.Path]::DirectorySeparatorChar) + [IO.Path]::DirectorySeparatorChar
    if (-not $resolved.StartsWith($allowed, [StringComparison]::OrdinalIgnoreCase) -or
        -not [IO.Path]::GetFileName($resolved).StartsWith("zenptt-support-fixtures-")) { throw "Unexpected fixture cleanup path" }
    Remove-Item -LiteralPath $resolved -Recurse -Force
}
exit 0
