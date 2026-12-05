$ErrorActionPreference = "Stop"
$fixture = Join-Path ([System.IO.Path]::GetTempPath()) ("zenptt-signing-" + [guid]::NewGuid().ToString("N"))
$android = Join-Path $fixture "android"
New-Item -ItemType Directory -Path $android | Out-Null
$privateAndroid = Join-Path $fixture "private/secrets/android"
New-Item -ItemType Directory -Path $privateAndroid | Out-Null
$properties = Join-Path $privateAndroid "signing.properties"
$resolve = Join-Path (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)) "scripts/get-signing-inputs.ps1"
$key = Join-Path $privateAndroid "named key.jks"
[System.IO.File]::WriteAllText($key, "synthetic fixture key")
$suffix = "`nstorePassword=fixture`nkeyAlias=fixture`nkeyPassword=fixture`n"
$cases = @(
    "storeFile=../private/secrets/android/named key.jks",
    "storeFile : ../private/secrets/android/named\ key.jks",
    "storeFile=../private/secrets/android/named\u0020key.jks",
    "storeFile=ignored`nstoreFile=../private/secrets/android/named\ \`n    key.jks"
)
foreach ($entry in $cases) {
    [System.IO.File]::WriteAllText($properties, $entry + $suffix)
    $actual = @(& $resolve -RepositoryRoot $fixture)
    if ($actual.Count -ne 2 -or $actual[0] -ne $properties -or $actual[1] -ne $key) {
        throw "Java properties signing resolution differs"
    }
}
$external = Join-Path ([System.IO.Path]::GetTempPath()) ("zenptt-key-" + [guid]::NewGuid().ToString("N") + ".jks")
[System.IO.File]::WriteAllText($external, "synthetic external key")
[System.IO.File]::WriteAllText($properties, "storeFile=" + $external.Replace('\', '\\') + $suffix)
$actual = @(& $resolve -RepositoryRoot $fixture)
if ($actual[1] -ne $external) { throw "External signing key path differs" }
foreach ($entry in @(("storeFile=missing.jks" + $suffix), "storeFile=../private/secrets/android/named key.jks")) {
    [System.IO.File]::WriteAllText($properties, $entry)
    $rejected = $false
    try { & $resolve -RepositoryRoot $fixture 2>$null | Out-Null } catch { $rejected = $true }
    if (-not $rejected) { throw "Invalid signing configuration was accepted" }
}
# Keep cleanup scoped to files created above, without recursive deletion.
Remove-Item -LiteralPath $properties, $key, $external
[System.IO.Directory]::Delete($android)
[System.IO.Directory]::Delete($privateAndroid)
[System.IO.Directory]::Delete((Split-Path -Parent $privateAndroid))
[System.IO.Directory]::Delete((Join-Path $fixture "private"))
[System.IO.Directory]::Delete($fixture)
Write-Output "Signing inputs: 7 deterministic fixtures passed"
exit 0
