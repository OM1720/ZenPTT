# APK release directory

Status: current

Purpose: identify the generated files served by the ZenPTT server.

Audience: developers and release owners.

Authority: this file owns the contract of the generated release directory; publication
scripts and server validation remain authoritative for mechanics.

Code anchors: `scripts/publish-apk.ps1` and `server/app/releases.py`.

Update when: generated filenames, immutability, metadata, retention, or download routes
change.

Configure the ignored `private/secrets/android/signing.properties` with the operator's key, then
run `scripts/publish-apk.ps1` from the repository root. A fresh checkout starts
with this directory empty of generated releases. The first release pipeline
checks the configured trusted signer and starting version floor. Later releases
also verify the existing release that the local server exposes. By default the publisher assembles the signed release APK. With `-SkipBuild` it
uses an existing APK and matching Gradle metadata. It copies the selected APK to `zenptt-<version_code>.apk` and updates `release.json`
with the current version, size, and SHA-256 metadata.

A published versioned APK is immutable. Publishing identical bytes with the
same `versionCode` reuses the file; different bytes are rejected and require a
higher `versionCode`. The development checkout can retain APK files for
local verification and private recovery.

Generated release files are ignored by Git and mounted read-only at
`/data/releases` by Compose. FastAPI exposes the current release through
`/app/latest` and `/app/download`. A versioned route serves the corresponding
file in the mounted directory. The [deployment installer](../../docs/DEPLOYMENT.md#failed-activation-and-older-source-versions)
owns the public release policy. Do not edit release metadata by hand.
