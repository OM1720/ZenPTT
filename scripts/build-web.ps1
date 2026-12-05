param([string]$EvidenceDirectory, [string]$ExportRoot, [string]$BuildRecipe,
      [string]$CaptureReportsDirectory, [switch]$ParentOwnsImage)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$webRoot = Join-Path $repoRoot "web"
$container = "zenptt-web-export-" + [guid]::NewGuid().ToString("N")
$image = "zenptt-web-build"
$dockerLabels = @()
$exportOwnership = $null
$workingRoot = $webRoot
if ($ExportRoot) {
    $workingRoot = [IO.Path]::GetFullPath($ExportRoot)
    if (Test-Path -LiteralPath $workingRoot) { throw "Isolated Web export must use a fresh directory" }
    New-Item -ItemType Directory -Path $workingRoot | Out-Null
    $image = "${container}:latest"
    $dockerLabels = @("--label", "org.zenptt.test.run=$container")
    $exportOwnership = Join-Path $workingRoot "docker-ownership.json"
    $python = Join-Path $repoRoot $(if ($IsWindows) { '.venv/Scripts/python.exe' } else { '.venv/bin/python' })
    $lifecycle = Join-Path $PSScriptRoot "test-run.py"
    & $python $lifecycle prepare-named $exportOwnership $container $image
    if ($LASTEXITCODE -ne 0) { throw "Unable to establish isolated Web build ownership" }
}
if ($ParentOwnsImage -and -not $ExportRoot) { throw "Only an isolated image can be handed to the parent" }
$recipe = if ($BuildRecipe) { @("--file", $BuildRecipe) } else { @() }
$created = $false
$buildFailed = $true
if ($EvidenceDirectory) {
    & python (Join-Path $PSScriptRoot "build-inputs.py") create --root $repoRoot `
        --output (Join-Path $EvidenceDirectory "inputs.json") --artifact web/package-lock.json
    if ($LASTEXITCODE -ne 0) { throw "Unable to freeze web build inputs" }
    Start-Transcript -LiteralPath (Join-Path $EvidenceDirectory "check.log") | Out-Null
}
try {
    & docker info --format '{{.ServerVersion}}'
    if ($LASTEXITCODE -ne 0) { throw "Docker Engine is required for the pinned web build" }
    $buildArgs = @('build')
    if ($exportOwnership) {
        $builder = & $python $lifecycle select-builder $exportOwnership
        if ($LASTEXITCODE) { throw "Cannot reserve Web build worker" }
        $buildArgs = @('buildx', 'build', '--builder', $builder, '--load')
    }
    & docker @buildArgs --tag $image @dockerLabels @recipe $webRoot
    if ($LASTEXITCODE -ne 0) { throw "Pinned web build or checks failed" }
    & docker create --name $container @dockerLabels $image | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Unable to create web export container" }
    $created = $true
    if ($CaptureReportsDirectory) {
        foreach ($name in @("v5-unit.json", "v5-codec.json")) {
            & docker cp "${container}:/app/$name" (Join-Path $CaptureReportsDirectory $name)
            if ($LASTEXITCODE -ne 0) { throw "Cannot retain exact build report: $name" }
        }
    }
    foreach ($directory in @("dist", "src/generated")) {
        $target = [System.IO.Path]::GetFullPath((Join-Path $workingRoot $directory))
        if (-not $target.StartsWith($workingRoot + [System.IO.Path]::DirectorySeparatorChar)) {
            throw "Web export target is outside web/"
        }
        if (Test-Path -LiteralPath $target) { Remove-Item -LiteralPath $target -Recurse -Force }
        New-Item -ItemType Directory -Path $target | Out-Null
        & docker cp "${container}:/app/$directory/." $target
        if ($LASTEXITCODE -ne 0) { throw "Unable to export $directory" }
    }
    Write-Output "Verified Linux web build exported to $workingRoot"
    $buildFailed = $false
} finally {
    try {
        if ($exportOwnership -and (-not $ParentOwnsImage -or $buildFailed)) {
            & $python $lifecycle cleanup $exportOwnership
            if ($LASTEXITCODE -ne 0) {
                if ($buildFailed) { Write-Warning "Web export cleanup also failed; retain the primary build error" }
                else { throw "Web export cleanup failed" }
            }
        } elseif ($created) {
            & docker rm $container | Out-Null
            if ($LASTEXITCODE -ne 0) {
                if ($buildFailed) { Write-Warning "Web export cleanup also failed; retain the primary build error" }
                else { throw "Web export cleanup failed" }
            }
        }
    } finally {
        if ($EvidenceDirectory) { Stop-Transcript | Out-Null }
    }
}
if ($EvidenceDirectory) {
    $distArtifact = [IO.Path]::GetRelativePath($repoRoot, (Join-Path $workingRoot "dist")).Replace('\', '/')
    $generatedArtifact = [IO.Path]::GetRelativePath($repoRoot, (Join-Path $workingRoot "src/generated")).Replace('\', '/')
    & python (Join-Path $PSScriptRoot "build-inputs.py") finish-local --root $repoRoot `
        --stage-directory $EvidenceDirectory --stage web-build --artifact $distArtifact --artifact $generatedArtifact
    if ($LASTEXITCODE -ne 0) { throw "Web build evidence differs from inputs" }
}
if ($ParentOwnsImage) { Set-Content -LiteralPath (Join-Path $workingRoot "image-tag.txt") -Value $image }
