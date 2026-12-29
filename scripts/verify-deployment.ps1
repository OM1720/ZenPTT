param(
    [Parameter(Mandatory)][string]$CandidateRecord,
    [Parameter(Mandatory)][string]$TargetProfile,
    [Parameter(Mandatory)][string]$RunDirectory
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$CandidateRecord = [System.IO.Path]::GetFullPath($CandidateRecord)
$TargetProfile = [System.IO.Path]::GetFullPath($TargetProfile)
$RunDirectory = [System.IO.Path]::GetFullPath($RunDirectory)
$profile = Get-Content -LiteralPath $TargetProfile -Raw | ConvertFrom-Json
& python (Join-Path $PSScriptRoot "delivery-pipeline.py") verify-candidate --root $repoRoot --candidate $CandidateRecord
if ($LASTEXITCODE -ne 0) { throw "Candidate changed before deployment verification" }
if ($profile.role -ne "production" -or -not $profile.target -or
    $profile.base_url -notmatch '^https://' -or $profile.configuration_sha256 -notmatch '^[0-9a-f]{64}$') {
    throw "Target profile requires role, target, trusted HTTPS origin and configuration_sha256"
}
& python (Join-Path $PSScriptRoot "delivery-pipeline.py") verify-deployment --root $repoRoot `
    --candidate $CandidateRecord --profile $TargetProfile --deployment (Join-Path $RunDirectory "deployment")
if ($LASTEXITCODE -ne 0) { throw "Deployment identity or evidence differs" }
Write-Output "Deployment verified for $($profile.target); no deployment was performed by this command."
