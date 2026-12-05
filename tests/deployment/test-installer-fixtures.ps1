param()

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "../..")).Path
# No Docker daemon or socket inside the fixture; only Linux utilities and command stubs.
& docker run --rm --entrypoint sh `
    -v "${repoRoot}/scripts/install-update.sh:/source/scripts/install-update.sh:ro" `
    -v "${repoRoot}/tests/deployment/fixtures/installer-controls.sh:/fixture.sh:ro" `
    docker:27.5.1-dind@sha256:aa3df78ecf320f5fafdce71c659f1629e96e9de0968305fe1de670e0ca9176ce `
    -c 'timeout -k 5 300 sh -c ''apk add --no-cache bash unzip coreutils python3 >/dev/null && tr -d "\r" </fixture.sh >/tmp/fixture.sh && bash /tmp/fixture.sh'''
if ($LASTEXITCODE -ne 0) { throw "Controlled installer fixtures failed" }
Write-Output "Controlled installer fixtures passed"
