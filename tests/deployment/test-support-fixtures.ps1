$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "../..")).Path
& docker run --rm `
    -v "${repoRoot}/scripts/collect-logs.sh:/source/collect-logs.sh:ro" `
    -v "${PSScriptRoot}/fixtures/collect-support.sh:/fixture.sh:ro" `
    ubuntu:24.04@sha256:4fbb8e6a8395de5a7550b33509421a2bafbc0aab6c06ba2cef9ebffbc7092d90 `
    bash -c "tr -d '\r' </fixture.sh | bash"
if ($LASTEXITCODE -ne 0) { throw "Controlled support collector fixtures failed" }
Write-Output "Support collector command routing and binary export passed"
