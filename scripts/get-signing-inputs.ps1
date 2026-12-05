param([string]$RepositoryRoot = (Split-Path -Parent $PSScriptRoot))

$ErrorActionPreference = "Stop"
$java = if ($env:JAVA_HOME) {
    Join-Path $env:JAVA_HOME $(if ($IsWindows) { "bin/java.exe" } else { "bin/java" })
} else {
    (Get-Command java -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
}
$encoded = @(& $java (Join-Path $PSScriptRoot "SigningInputs.java") $RepositoryRoot)
if ($LASTEXITCODE -ne 0 -or $encoded.Count -ne 2) {
    throw "Unable to resolve the configured Android signing inputs"
}
foreach ($value in $encoded) {
    [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($value))
}
