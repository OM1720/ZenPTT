param([Parameter(Mandatory)][string]$RunDirectory, [switch]$IsolatedExport)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$RunDirectory = [IO.Path]::GetFullPath($RunDirectory)
$reports = Join-Path $RunDirectory 'v5-web-cases'
if (Test-Path -LiteralPath $reports) { throw 'V5 local report directory already exists' }
New-Item -ItemType Directory -Path $reports | Out-Null
$recipe = Join-Path $reports 'Dockerfile.capture'
$original = [IO.File]::ReadAllText((Join-Path $root 'web/Dockerfile'))
$needle = 'RUN npm run check && npm run test:codec'
if (($original.Split($needle).Count - 1) -ne 1) { throw 'Pinned web build recipe changed' }
# The same lint, complete unit suite, build and native/WASM suite execute once.
$replacement = 'RUN npm run lint && npm run test -- --reporter=default --reporter=json --outputFile=/app/v5-unit.json && npm run build && npm run test:codec -- --reporter=default --reporter=json --outputFile=/app/v5-codec.json'
# Invalidate only the final verification layer.
$replacement = "ARG ZENPTT_LOCAL_TEST_RUN=$([guid]::NewGuid().ToString('N'))" + [Environment]::NewLine + $replacement
[IO.File]::WriteAllText($recipe, $original.Replace($needle, $replacement))
$build = @{
    EvidenceDirectory = Join-Path $RunDirectory 'web-build'
    BuildRecipe = $recipe
    CaptureReportsDirectory = $reports
}
if ($IsolatedExport) {
    $build.ExportRoot = Join-Path $RunDirectory 'web-export'
    $build.ParentOwnsImage = $true
}
& (Join-Path $root 'scripts/build-web.ps1') @build
if ($LASTEXITCODE -ne 0) { throw 'Public local phase failed' }
$python = Join-Path $root $(if ($IsWindows) { '.venv/Scripts/python.exe' } else { '.venv/bin/python' })
& $python (Join-Path $PSScriptRoot 'check-v5-local.py') --root $root --run $RunDirectory
if ($LASTEXITCODE -ne 0) { throw 'V5 local case provenance failed' }
