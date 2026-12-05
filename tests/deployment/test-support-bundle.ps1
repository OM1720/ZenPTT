param([string]$ProjectName)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$tempDirectory = Join-Path ([System.IO.Path]::GetTempPath()) (
    "zenptt-support-test-" + [guid]::NewGuid()
)
$runtimeDirectory = Join-Path $tempDirectory "runtime"
$archivePath = Join-Path $tempDirectory "support/zenptt-support-latest.tar.gz"
$extractDirectory = Join-Path $tempDirectory "extracted"
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
$containerName = "zenptt-support-check-" + [guid]::NewGuid().ToString("N")
$selectedProject = if ($ProjectName) { $ProjectName } else { $env:COMPOSE_PROJECT_NAME }
$projectEnvironment = if ($selectedProject) { @('--env', "COMPOSE_PROJECT_NAME=$selectedProject") } else { @() }
$passed = $false

try {
    New-Item -ItemType Directory -Path $runtimeDirectory | Out-Null
    Copy-Item -LiteralPath (Join-Path $repoRoot "compose.yaml") -Destination $runtimeDirectory
    Copy-Item -LiteralPath (Join-Path $repoRoot "server.local.env") `
        -Destination (Join-Path $runtimeDirectory "server.env")
    Copy-Item -LiteralPath (Join-Path $repoRoot "server.local.env") `
        -Destination (Join-Path $runtimeDirectory "server.local.env")

    $collector = [System.IO.File]::ReadAllText(
        (Join-Path $repoRoot "scripts/collect-logs.sh")
    ).Replace("`r`n", "`n")
    [System.IO.File]::WriteAllText(
        (Join-Path $runtimeDirectory "collect-logs.sh"),
        $collector,
        $utf8NoBom
    )
    [System.IO.File]::WriteAllText(
        (Join-Path $runtimeDirectory "bundle-manifest.env"),
        "APK_VERSION_NAME=test`n",
        $utf8NoBom
    )

    & docker run --rm --name $containerName @projectEnvironment `
        -v /var/run/docker.sock:/var/run/docker.sock `
        -v "${tempDirectory}:/deployment" `
        -w /deployment/runtime `
        docker:27-cli `
        sh -c "apk add --no-cache bash >/dev/null && bash collect-logs.sh"
    if ($LASTEXITCODE -ne 0) { throw "Linux support bundle collection failed" }
    if (-not (Test-Path -LiteralPath $archivePath -PathType Leaf)) {
        throw "Support bundle was not created"
    }

    $entries = @(& tar -tzf $archivePath | ForEach-Object { $_ -replace '^\./', '' })
    if ($LASTEXITCODE -ne 0) { throw "Support bundle cannot be read" }
    foreach ($requiredEntry in @(
        "summary.txt", "server.log", "caddy.log", "echo-supervisor.log", "diagnostics/",
        "diagnostics-before.txt", "diagnostics-after.txt", "diagnostics-copied.txt"
    )) {
        if ($requiredEntry -notin $entries) {
            throw "Support bundle is missing $requiredEntry"
        }
    }
    if (@($entries | Where-Object { $_ -eq "server.env" -or $_ -like "*/server.env" }).Count -ne 0) {
        throw "Support bundle must not contain server.env"
    }

    New-Item -ItemType Directory -Path $extractDirectory | Out-Null
    & tar -xzf $archivePath -C $extractDirectory
    if ($LASTEXITCODE -ne 0) { throw "Support bundle extraction failed" }
    if ((Get-Item -LiteralPath (Join-Path $extractDirectory "server.log")).Length -eq 0) {
        throw "Collected server log is empty"
    }
    $reports = @(Get-ChildItem -LiteralPath (Join-Path $extractDirectory "diagnostics") -Filter "*.json" -File)
    if ($reports.Count -eq 0) {
        throw "Support bundle contains no client diagnostic reports"
    }
    $collectionStatus = @(Get-Content -LiteralPath (Join-Path $extractDirectory "summary.txt") |
        Where-Object { $_ -like "Diagnostics collection:*" })
    if ($collectionStatus.Count -ne 1 -or
        $collectionStatus[0] -cne "Diagnostics collection: complete (files visible during collection)") {
        throw "Support bundle diagnostic collection is incomplete"
    }
    [string[]]$expectedInventory = @($reports | ForEach-Object { "$($_.Name) $($_.Length)" })
    [Array]::Sort($expectedInventory, [StringComparer]::Ordinal)
    $expectedText = ($expectedInventory -join "`n") + "`n"
    foreach ($name in @("diagnostics-before.txt", "diagnostics-after.txt", "diagnostics-copied.txt")) {
        if ([System.IO.File]::ReadAllText((Join-Path $extractDirectory $name)) -cne $expectedText) {
            throw "Support bundle inventory does not match collected reports: $name"
        }
    }

    $passed = $true
    Write-Output "Support bundle collection passed"
} finally {
    if ($passed -and (Test-Path -LiteralPath $tempDirectory)) {
        $target = [IO.Path]::GetFullPath($tempDirectory)
        if ([IO.Path]::GetDirectoryName($target) -ne [IO.Path]::GetTempPath().TrimEnd([IO.Path]::DirectorySeparatorChar)) {
            throw "Unexpected support fixture path"
        }
        Remove-Item -LiteralPath $target -Recurse -Force
    } elseif (Test-Path -LiteralPath $tempDirectory) {
        Write-Output "Failed support bundle retained: $tempDirectory"
    }
}
