#Requires -Version 7.0
[CmdletBinding(DefaultParameterSetName='Component')]
param(
    [Parameter(Mandatory, ParameterSetName='Component')]
    [ValidateSet('Server','Headless','Android','Web','Infrastructure','Deployment')][string]$Component,
    [Parameter(Mandatory, ParameterSetName='All')][switch]$All,
    [string]$RunDirectory,
    [switch]$RetainEvidence,
    [string]$CandidateRecord
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv/Scripts/python.exe'
$selection = if ($All) { 'All' } else { $Component }
$arguments = @($selection, '--pwsh', (Get-Process -Id $PID).Path)
if ($RunDirectory) { $arguments += @('--run-directory', $RunDirectory) }
if ($RetainEvidence) { $arguments += '--retain-evidence' }
if ($CandidateRecord) { $arguments += @('--candidate-record', $CandidateRecord) }
& $python -B (Join-Path $PSScriptRoot 'test-local.py') @arguments
exit $LASTEXITCODE
