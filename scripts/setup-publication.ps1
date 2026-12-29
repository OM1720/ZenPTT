param([string]$PublicRoot, [string]$PublicRemote)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$version = "8.30.1"
$archiveName = "gitleaks_${version}_windows_x64.zip"
$archiveHash = "d29144deff3a68aa93ced33dddf84b7fdc26070add4aa0f4513094c8332afc4e"

Push-Location $repoRoot
try {
    & git rev-parse --verify --quiet HEAD | Out-Null
    $hasHead = $LASTEXITCODE -eq 0
    if ($hasHead) {
        $roots = @(& git rev-list --max-parents=0 HEAD)
        if ($LASTEXITCODE -ne 0 -or $roots.Count -ne 1) {
            throw "Publication requires exactly one Git root"
        }
        $configuredRoot = & git config --local --get zenptt.publicRoot
        if (-not $PublicRoot) { $PublicRoot = if ($configuredRoot) { $configuredRoot } else { $roots[0] } }
        if ($PublicRoot -ne $roots[0]) { throw "Configured publication root differs from this checkout" }
    } elseif ($PublicRoot) {
        throw "Create the reviewed initial commit before pinning its root"
    }
    $existingHooks = & git config --local --get core.hooksPath
    if ($existingHooks -and $existingHooks -ne ".githooks") {
        throw "Custom hooks are already configured. Integrate them before enabling publication hooks."
    }
    $toolDirectory = Join-Path $repoRoot "private/tools/gitleaks/$version"
    $scanner = Join-Path $toolDirectory "gitleaks.exe"
    $installedScanner = Get-Command gitleaks -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not (Test-Path -LiteralPath $scanner) -and $installedScanner) { $scanner = $installedScanner.Source }
    if (-not (Test-Path -LiteralPath $scanner)) {
        if (-not $IsWindows -or $env:PROCESSOR_ARCHITECTURE -ne "AMD64") {
            throw "This installer supports Windows x64. See docs/DEVELOPMENT_WORKFLOW.md for other systems."
        }
        New-Item -ItemType Directory -Path $toolDirectory -Force | Out-Null
        & gh release download "v$version" --repo gitleaks/gitleaks `
            --pattern $archiveName --dir $toolDirectory --clobber
        if ($LASTEXITCODE -ne 0) { throw "Unable to download the pinned Gitleaks release" }
        $archive = Join-Path $toolDirectory $archiveName
        if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant() -ne $archiveHash) {
            throw "Gitleaks archive checksum mismatch"
        }
        Expand-Archive -LiteralPath $archive -DestinationPath $toolDirectory -Force
        Remove-Item -LiteralPath $archive
    }
    $installedVersion = & $scanner version
    if ($LASTEXITCODE -ne 0 -or $installedVersion -ne $version) {
        throw "Unexpected Gitleaks version"
    }
    if ($PublicRoot) {
        & git config --local zenptt.publicRoot $PublicRoot
        if ($LASTEXITCODE -ne 0) { throw "Unable to record the public Git root" }
    }
    if (-not $PublicRemote) {
        $PublicRemote = & git config --local --get zenptt.publicRemote
        if (-not $PublicRemote) {
            $PublicRemote = & git remote get-url --push origin 2>$null
        }
    }
    if ($PublicRemote) {
        & git config --local zenptt.publicRemote $PublicRemote
        if ($LASTEXITCODE -ne 0) { throw "Unable to record the public Git remote" }
    }
    & git config --local core.hooksPath .githooks
    if ($LASTEXITCODE -ne 0) { throw "Unable to enable publication hooks" }
    Write-Output "Publication hooks enabled. Local commits and pushes still require separate user commands."
    if (-not $hasHead) { Write-Output "After the initial commit, rerun this script to pin its Git root before pushing." }
    if (-not $PublicRemote) { Write-Output "Before pushing, rerun with -PublicRemote <exact-push-url>." }
} finally {
    Pop-Location
}
