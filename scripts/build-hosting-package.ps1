param(
    [Parameter(Mandatory)][string]$ExistingAndroidApkManifest,
    [string]$CandidateDirectory,
    [string]$WebBuildEvidence,
    [string]$CaddyBuildEvidence,
    [switch]$ReusePublishedApk,
    [switch]$SkipChecks,
    [string]$ExternalCheckRunner,
    [string]$AndroidWorkDirectory,
    [string]$TargetEnv
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$serverEnv = if ($TargetEnv) {
    [System.IO.Path]::GetFullPath($TargetEnv)
} else {
    Join-Path $repoRoot "private/secrets/server.env"
}
$collectLogs = Join-Path $PSScriptRoot "collect-logs.sh"
$installer = Join-Path $PSScriptRoot "install-update.sh"
$thirdPartyNotices = Join-Path $repoRoot "android/app/src/main/assets/THIRD_PARTY_NOTICES.txt"
$evidence = Join-Path $PSScriptRoot "build-inputs.py"
$pipeline = Join-Path $PSScriptRoot "delivery-pipeline.py"
if ($SkipChecks -or $ExternalCheckRunner -or $AndroidWorkDirectory) {
    throw "The builder only constructs candidates. Use test-local.ps1 explicitly; SkipChecks was removed."
}
# ReusePublishedApk is a compatibility spelling; reuse is now mandatory.
$ExistingAndroidApkManifest = [System.IO.Path]::GetFullPath($ExistingAndroidApkManifest)
if ($PSBoundParameters.ContainsKey("CaddyBuildEvidence")) { throw "CaddyBuildEvidence was removed; use the pinned upstream image in compose.yaml." }
$provenanceDigest = (Get-FileHash -LiteralPath $ExistingAndroidApkManifest).Hash
& python $evidence verify-apks --root $repoRoot --manifest $ExistingAndroidApkManifest
if ($LASTEXITCODE -ne 0) { throw "Existing APK provenance does not match current inputs" }
$provenance = Get-Content -LiteralPath $ExistingAndroidApkManifest -Raw | ConvertFrom-Json
if (-not $provenance.artifacts.application.certificate_sha256) { throw "APK signing provenance is required" }
if (-not $env:ANDROID_HOME) {
    $defaultSdk = Join-Path $env:LOCALAPPDATA "Android/Sdk"
    if (Test-Path -LiteralPath $defaultSdk) { $env:ANDROID_HOME = $defaultSdk }
}
if (-not $env:ANDROID_HOME) { throw "ANDROID_HOME is required to verify the existing APK signature" }
$signer = Join-Path $env:ANDROID_HOME $(if ($IsWindows) { "build-tools/35.0.0/apksigner.bat" } else { "build-tools/35.0.0/apksigner" })
$signature = & $signer verify --print-certs (Join-Path $repoRoot $provenance.artifacts.application.path)
if ($LASTEXITCODE -ne 0 -or ($signature -join "`n") -notmatch [regex]::Escape($provenance.artifacts.application.certificate_sha256)) {
    throw "Existing APK signature differs from provenance"
}
$releaseDirectory = Join-Path $repoRoot "server\releases"
$releasePath = Join-Path $releaseDirectory "release.json"
$release = Get-Content -LiteralPath $releasePath -Raw | ConvertFrom-Json
$apkPath = Join-Path $releaseDirectory ("zenptt-{0}.apk" -f $release.version_code)
$apk = Get-Item -LiteralPath $apkPath
$apkHash = (Get-FileHash -LiteralPath $apkPath -Algorithm SHA256).Hash.ToLowerInvariant()

if ($apkHash -ne $release.sha256 -or $apk.Length -ne $release.size_bytes) {
    throw "Published APK does not match release.json"
}
$aapt = Join-Path $env:ANDROID_HOME $(if ($IsWindows) { "build-tools/35.0.0/aapt.exe" } else { "build-tools/35.0.0/aapt" })
$badging = (& $aapt dump badging $apkPath) -join "`n"
if ($LASTEXITCODE -ne 0 -or $badging -notmatch "(?m)^package: name='app\.zenptt' " -or
    $badging -notmatch ("versionCode='" + [regex]::Escape([string]$release.version_code) + "'") -or
    $badging -notmatch ("versionName='" + [regex]::Escape([string]$release.version_name) + "'")) {
    throw "APK embedded version differs from release metadata"
}
if ($badging -match "(?m)^application-debuggable\s*$") {
    throw "Hosting requires a non-debuggable APK"
}
$manifest = (& $aapt dump xmltree $apkPath AndroidManifest.xml) -join "`n"
if ($LASTEXITCODE -ne 0 -or $manifest -notmatch '(?m)^\s*A: android:usesCleartextTraffic\([^\r\n]+?\)=\(type 0x12\)0x0+\s*$') {
    throw "Hosting requires an APK manifest that disables cleartext traffic"
}

if (-not $CandidateDirectory) { $CandidateDirectory = Join-Path $repoRoot ("dist/candidates/" + [guid]::NewGuid().ToString("N")) }
$CandidateDirectory = [System.IO.Path]::GetFullPath($CandidateDirectory)
$allowedRoot = [System.IO.Path]::GetFullPath((Join-Path $repoRoot "dist/candidates"))
if (-not $CandidateDirectory.StartsWith($allowedRoot + [System.IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
    throw "Candidates must stay below dist/candidates"
}
if (Test-Path -LiteralPath $CandidateDirectory) { throw "Candidate directory already exists; preserve it and select a fresh directory" }
New-Item -ItemType Directory -Path $CandidateDirectory | Out-Null
$candidateProvenance = Join-Path $CandidateDirectory "android-apks.json"
Copy-Item -LiteralPath $ExistingAndroidApkManifest -Destination $candidateProvenance -ErrorAction Stop
if ((Get-FileHash -LiteralPath $candidateProvenance).Hash -ne $provenanceDigest) {
    throw "Candidate APK provenance changed during copy"
}
$ExistingAndroidApkManifest = $candidateProvenance
$outputDirectory = Join-Path $CandidateDirectory "package"
$inputManifest = Join-Path $CandidateDirectory "inputs.json"
$manifestArgs = @("create", "--root", $repoRoot, "--output", $inputManifest,
    "--artifact", $serverEnv, "--artifact", "server/releases/release.json",
    "--artifact", $provenance.artifacts.application.path,
    "--local-input", $ExistingAndroidApkManifest)
& python $evidence @manifestArgs
if ($LASTEXITCODE -ne 0) { throw "Unable to freeze candidate inputs" }
Start-Transcript -LiteralPath (Join-Path $CandidateDirectory "build.log") | Out-Null
try {
    if ($WebBuildEvidence) {
        & python $evidence verify-local --root $repoRoot --stage-directory $WebBuildEvidence --stage web-build
    } else {
        & (Join-Path $PSScriptRoot "build-web.ps1")
    }
    if ($LASTEXITCODE -ne 0) { throw "Pinned web build failed" }
    & (Join-Path $PSScriptRoot "test-shell-scripts.ps1")
    if ($LASTEXITCODE -ne 0) { throw "ShellCheck failed" }
} finally { Stop-Transcript | Out-Null }
$firstLine = Get-Content -LiteralPath $serverEnv -TotalCount 1
if ($firstLine -notmatch '^ZENPTT_DOMAIN=[A-Za-z0-9][A-Za-z0-9.-]*[A-Za-z0-9]$') {
    throw "The first server.env line must contain ZENPTT_DOMAIN"
}
$serverDomain = $firstLine.Substring($firstLine.IndexOf('=') + 1)

$tempDirectory = Join-Path ([System.IO.Path]::GetTempPath()) (
    "zenptt-hosting-" + [guid]::NewGuid()
)
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)

Start-Transcript -LiteralPath (Join-Path $CandidateDirectory "build.log") -Append | Out-Null
try {
    $stage = New-Item -ItemType Directory -Path $tempDirectory
    $stageServer = New-Item -ItemType Directory -Path (Join-Path $stage "server")
    $stageApp = New-Item -ItemType Directory -Path (Join-Path $stageServer "app")
    $stageReleases = New-Item -ItemType Directory -Path (Join-Path $stageServer "releases")
    $stageHeadless = New-Item -ItemType Directory -Path (Join-Path $stage "headless")
    $stageWeb = New-Item -ItemType Directory -Path (Join-Path $stage "web")
    Copy-Item -LiteralPath (Join-Path $repoRoot "web\dist") -Destination $stageWeb -Recurse

    Copy-Item -LiteralPath (Join-Path $repoRoot "compose.yaml") -Destination $stage
    Copy-Item -LiteralPath (Join-Path $repoRoot "Caddyfile") -Destination $stage
    Copy-Item -LiteralPath (Join-Path $repoRoot "index.html") -Destination $stage
    Copy-Item -LiteralPath $thirdPartyNotices -Destination $stage
    $collectLogsText = [System.IO.File]::ReadAllText($collectLogs).Replace("`r`n", "`n")
    [System.IO.File]::WriteAllText(
        (Join-Path $stage "collect-logs.sh"),
        $collectLogsText,
        $utf8NoBom
    )
    Copy-Item -LiteralPath (Join-Path $repoRoot "server\Dockerfile") -Destination $stageServer
    Copy-Item -LiteralPath (Join-Path $repoRoot "server\pyproject.toml") -Destination $stageServer
    Copy-Item -LiteralPath (Join-Path $repoRoot "server\requirements.lock") -Destination $stageServer
    Get-ChildItem -LiteralPath (Join-Path $repoRoot "server\app") -Filter "*.py" -File |
        Copy-Item -Destination $stageApp
    Copy-Item -LiteralPath $releasePath -Destination $stageReleases
    Copy-Item -LiteralPath (Join-Path $repoRoot "headless\Dockerfile") -Destination $stageHeadless
    Copy-Item -LiteralPath (Join-Path $repoRoot "headless\pyproject.toml") -Destination $stageHeadless
    Copy-Item -LiteralPath (Join-Path $repoRoot "headless\requirements.lock") -Destination $stageHeadless
    Copy-Item -LiteralPath (Join-Path $repoRoot "headless\src") -Destination $stageHeadless -Recurse

    $manifest = @(
        "BUNDLE_SCHEMA_VERSION=1"
        "ZENPTT_DOMAIN=$serverDomain"
        "APK_VERSION_CODE=$($release.version_code)"
        "APK_VERSION_NAME=$($release.version_name)"
        "APK_SHA256=$apkHash"
        "APK_SIZE_BYTES=$($apk.Length)"
    ) -join "`n"
    [System.IO.File]::WriteAllText(
        (Join-Path $stage "bundle-manifest.env"),
        $manifest + "`n",
        $utf8NoBom
    )

    New-Item -ItemType Directory -Path $outputDirectory | Out-Null

    $zipPath = Join-Path $outputDirectory "zenptt-server.zip"
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [System.IO.Compression.ZipFile]::Open(
        $zipPath,
        [System.IO.Compression.ZipArchiveMode]::Create
    )
    try {
        Get-ChildItem -LiteralPath $stage -Recurse -File |
            Where-Object {
                $_.Extension -ne ".pyc" -and
                $_.FullName -notmatch '[\\/](?:__pycache__|[^\\/]+\.egg-info)[\\/]'
            } |
            ForEach-Object {
            $entryName = $_.FullName.Substring($stage.FullName.Length + 1).Replace('\', '/')
            [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile(
                $archive,
                $_.FullName,
                $entryName,
                [System.IO.Compression.CompressionLevel]::Optimal
            ) | Out-Null
        }
    } finally {
        $archive.Dispose()
    }

    $archiveCheck = [System.IO.Compression.ZipFile]::OpenRead($zipPath)
    try {
        $entryNames = @($archiveCheck.Entries | ForEach-Object FullName)
        $requiredEntries = @(
            "bundle-manifest.env"
            "Caddyfile"
            "index.html"
            "THIRD_PARTY_NOTICES.txt"
            "compose.yaml"
            "collect-logs.sh"
            "server/Dockerfile"
            "server/releases/release.json"
            "headless/Dockerfile"
            "headless/src/zenptt_headless/echo_supervisor.py"
            "web/dist/index.html"
            "web/dist/manifest.webmanifest"
            "web/dist/icons/apple-touch-icon.png"
            "web/dist/icons/zenptt-192.png"
            "web/dist/icons/zenptt-512.png"
            "web/dist/licenses/OPUS-LICENSE.txt"
            "web/dist/licenses/ICONS-LICENSE.txt"
            "web/dist/licenses/THIRD-PARTY-NOTICES.txt"
        )
        foreach ($requiredEntry in $requiredEntries) {
            if ($requiredEntry -notin $entryNames) {
                throw "Hosting ZIP is missing $requiredEntry"
            }
        }
        if (@($entryNames | Where-Object { $_.Contains('\') -or $_.StartsWith('/') }).Count -ne 0) {
            throw "Hosting ZIP contains a non-Linux path"
        }
        foreach ($extension in @("js", "css", "wasm")) {
            if (-not ($entryNames -match "^web/dist/assets/.+\.$extension$")) {
                throw "Hosting ZIP is missing a web $extension asset"
            }
        }
        if (@($entryNames | Where-Object { $_ -match '(^|/)(?:__pycache__|[^/]+\.egg-info)/|\.pyc$' }).Count -ne 0) {
            throw "Hosting ZIP contains generated Python files"
        }
        if (@($entryNames | Where-Object {
            $_ -match '(^|/)qrz_bot\.py$' -or
            $_ -match '(^|/)QRZ\.(MP3|pcm)$' -or
            $_ -eq 'headless/compose.yaml' -or
            $_ -match '^examples/qrz_bot/'
        }).Count -ne 0) {
            throw "Hosting ZIP contains QRZ example files"
        }
    } finally {
        $archiveCheck.Dispose()
    }

    Copy-Item -LiteralPath $apkPath -Destination (Join-Path $outputDirectory "zenptt.apk")
    Copy-Item -LiteralPath $serverEnv -Destination (Join-Path $outputDirectory "server.env")

    $installerText = [System.IO.File]::ReadAllText($installer).Replace("`r`n", "`n")
    [System.IO.File]::WriteAllText(
        (Join-Path $outputDirectory "install-update.sh"),
        $installerText,
        $utf8NoBom
    )

    $files = Get-ChildItem -LiteralPath $outputDirectory -File
    $expected = @("zenptt-server.zip", "zenptt.apk", "install-update.sh", "server.env")
    if ($files.Count -ne 4 -or @($files.Name | Where-Object { $_ -notin $expected }).Count -ne 0) {
        throw "Hosting output must contain exactly four files"
    }

    & docker run --rm -v "$($outputDirectory):/bundle:ro" ubuntu:24.04@sha256:4fbb8e6a8395de5a7550b33509421a2bafbc0aab6c06ba2cef9ebffbc7092d90 bash -n /bundle/install-update.sh
    if ($LASTEXITCODE -ne 0) { throw "Linux installer syntax check failed" }
    & docker run --rm -v "$($stage.FullName):/runtime:ro" ubuntu:24.04@sha256:4fbb8e6a8395de5a7550b33509421a2bafbc0aab6c06ba2cef9ebffbc7092d90 bash -n /runtime/collect-logs.sh
    if ($LASTEXITCODE -ne 0) { throw "Linux log collector syntax check failed" }

    & python $pipeline candidate --root $repoRoot --package $outputDirectory `
        --provenance $ExistingAndroidApkManifest --inputs $inputManifest --target-env $serverEnv `
        --output (Join-Path $CandidateDirectory "candidate.json")
    if ($LASTEXITCODE -ne 0) { throw "Candidate identity validation failed" }
    Write-Output "Candidate constructed (not accepted): $CandidateDirectory"
    $files | Sort-Object Name | ForEach-Object {
        Write-Output ("  {0} ({1} bytes)" -f $_.Name, $_.Length)
    }
} finally {
    Stop-Transcript | Out-Null
    if (Test-Path -LiteralPath $tempDirectory) {
        Remove-Item -LiteralPath $tempDirectory -Recurse -Force
    }
}
