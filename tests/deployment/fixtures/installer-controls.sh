#!/usr/bin/env bash
set -Eeuo pipefail

# File and command fixtures only: no Docker socket, services or elapsed-time assertions.
readonly SOURCE=/source/scripts/install-update.sh
work="$(mktemp -d)"
trap 'rm -rf -- "$work"' EXIT
mkdir -p "$work/bin"
export TRACE="$work/commands.log"
export PATH="$work/bin:$PATH"

cat >"$work/bin/docker" <<'EOF'
#!/usr/bin/env bash
set -Eeuo pipefail
printf '%s\n' "$*" >>"$TRACE"
case "$*" in
    'compose --env-file server.env config --quiet'|\
    'compose --env-file server.env build zenptt-server echo-supervisor') ;;
    'compose --env-file server.env config caddy')
        printf 'services:\n  zenptt-server:\n    image: dependency-image\n  caddy:\n    image: caddy:fixture@sha256:%064d\n' 0
        ;;
    'compose --env-file server.env pull caddy') [[ "$SCENARIO" != pull-error ]] || exit 27 ;;
    'compose --env-file server.env down --remove-orphans')
        if [[ "$SCENARIO" == stop-error && -f candidate-marker && "$PWD" == */runtime ]]; then
            exit 47
        fi
        ;;
    'ps -q --filter label=com.docker.compose.project=zenptt') ;;
    'compose --env-file server.env up -d --no-build --force-recreate --remove-orphans')
        test -f candidate-marker
        [[ "$SCENARIO" == state-error ]] || exit 42
        ;;
    'compose --env-file server.env ps --all')
        test -f candidate-marker
        printf 'candidate unhealthy\n'
        ;;
    'compose --env-file server.env logs --no-color --timestamps --tail 200 zenptt-server echo-supervisor caddy')
        test -f candidate-marker
        printf 'original candidate startup error\n'
        [[ "$SCENARIO" != log-error ]] || exit 23
        ;;
    *) printf 'Unexpected Docker call: %s\n' "$*" >&2; exit 99 ;;
esac
EOF
cat >"$work/bin/timeout" <<'EOF'
#!/usr/bin/env bash
set -Eeuo pipefail
[[ "$1" == --kill-after=5s && ( "$2" == 15 || "$2" == 30 ) ]]
shift 2
if [[ "$SCENARIO" == log-timeout && "$*" == *' logs '* ]]; then
    printf 'injected log collection timeout\n'
    printf 'log-timeout\n' >>"$TRACE"
    exit 124
fi
exec "$@"
EOF
chmod 0755 "$work/bin/docker" "$work/bin/timeout"

permission_case() (
    local deployment="$work/permissions"
    mkdir -p "$deployment"
    tr -d '\r' <"$SOURCE" >"$deployment/install-update.sh"
    python3 - "$deployment" <<'PY'
import hashlib
import json
from pathlib import Path
import sys
import zipfile

root = Path(sys.argv[1])
apk = b'controlled installer APK'
(root / 'zenptt.apk').write_bytes(apk)
(root / 'server.env').write_text('ZENPTT_DOMAIN=ptt.test\n')
release = dict(version_code=1, version_name='1.2.3',
               sha256=hashlib.sha256(apk).hexdigest(), size_bytes=len(apk))
entries = {name: 'fixture' for name in (
    'compose.yaml', 'Caddyfile', 'index.html', 'collect-logs.sh',
    'server/Dockerfile', 'server/app/main.py', 'headless/Dockerfile',
    'headless/src/zenptt_headless/echo_supervisor.py', 'web/dist/index.html',
    'web/dist/manifest.webmanifest', 'web/dist/icons/apple-touch-icon.png',
    'web/dist/icons/zenptt-192.png', 'web/dist/icons/zenptt-512.png',
    'web/dist/licenses/OPUS-LICENSE.txt', 'web/dist/licenses/ICONS-LICENSE.txt',
    'web/dist/licenses/THIRD-PARTY-NOTICES.txt', 'web/dist/assets/app.js',
    'web/dist/assets/app.css', 'web/dist/assets/app.wasm')}
entries['server/releases/release.json'] = json.dumps(release, indent=2)
entries['bundle-manifest.env'] = (
    'BUNDLE_SCHEMA_VERSION=1\nZENPTT_DOMAIN=ptt.test\n'
    'APK_VERSION_CODE=1\nAPK_VERSION_NAME=1.2.3\n'
    f'APK_SHA256={release["sha256"]}\nAPK_SIZE_BYTES={len(apk)}\n')
with zipfile.ZipFile(root / 'zenptt-server.zip', 'w') as archive:
    for name, content in entries.items():
        entry = zipfile.ZipInfo(name)
        entry.create_system = 0
        entry.external_attr = 0x20
        archive.writestr(entry, content)
PY
    # shellcheck source=/dev/null
    source "$deployment/install-update.sh"
    umask 077
    validate_bundle
    [[ "$(umask)" == 0077 ]]
    [[ "$(stat -c '%a' "$staging_dir/server.env")" == 600 ]]
    python3 - "$staging_dir" <<'PY'
import os
from pathlib import Path
import stat
import sys

root = Path(sys.argv[1])
for relative in ('server/app/main.py', 'server/releases/release.json',
                 'server/releases/zenptt-1.apk', 'web/dist/index.html'):
    path = root / relative
    assert stat.S_IMODE(path.stat().st_mode) == 0o644, relative
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o755, relative
    pid = os.fork()
    if pid == 0:
        # Containers access mounted/copied public subtrees, not the private staging root.
        os.chdir(path.parent)
        os.setgid(10001)
        os.setuid(10001)
        Path(path.name).read_bytes()
        os._exit(0)
    _, status = os.waitpid(pid, 0)
    assert status == 0, relative
PY
    cleanup
    printf 'Restrictive umask: public files readable by UID 10001, configuration private\n'

    python3 - "$ARCHIVE" <<'PY'
import sys
import zipfile

with zipfile.ZipFile(sys.argv[1], 'a') as archive:
    archive.writestr('server/releases/zenptt-2.apk', b'embedded fixture APK')
PY
    if (validate_bundle) >"$deployment/embedded-apk.log" 2>&1; then
        printf 'Installer accepted an APK embedded in the server archive\n' >&2
        exit 1
    fi
    grep -Fq 'APK files must be delivered separately as zenptt.apk.' "$deployment/embedded-apk.log"
)

activation_failure_case() (
    local SCENARIO="$1"
    export SCENARIO
    local deployment="$work/$SCENARIO" result expected=0 diagnostics
    local -a diagnostic_dirs
    mkdir -p "$deployment/runtime" "$deployment/.staging.Abc123"
    tr -d '\r' <"$SOURCE" >"$deployment/install-update.sh"
    printf 'ZENPTT_DOMAIN=ptt.test\n' >"$deployment/server.env"
    cp "$deployment/server.env" "$deployment/runtime/server.env"
    cp "$deployment/server.env" "$deployment/.staging.Abc123/server.env"
    touch "$deployment/runtime/old-marker" "$deployment/.staging.Abc123/candidate-marker" "$deployment/.staging.Abc123/compose.yaml"
    : >"$TRACE"
    # shellcheck source=/dev/null
    source "$deployment/install-update.sh"
    staging_dir="$deployment/.staging.Abc123"
    attempt="$SCENARIO"
    set +e
    (deploy) >"$deployment/installer.log" 2>&1
    result=$?
    set -e
    [[ "$result" == 42 ]]
    test -f "$deployment/runtime/candidate-marker"
    test ! -e "$deployment/runtime/old-marker"
    test ! -e "$deployment/previous"
    test ! -e "$APPLIED"
    grep -Fq 'Activation failed (exit 42)' "$deployment/installer.log"
    diagnostic_dirs=("$deployment"/failed-diagnostics.*)
    [[ "${#diagnostic_dirs[@]}" == 1 && -d "${diagnostic_dirs[0]}" ]]
    diagnostics="${diagnostic_dirs[0]}"
    [[ "$(cat "$diagnostics/activation-exit-code.txt")" == 42 ]]
    case "$SCENARIO" in log-error|log-timeout) expected=1 ;; esac
    [[ "$(cat "$diagnostics/collection-exit-code.txt")" == "$expected" ]]
    [[ "$(stat -c '%a' "$diagnostics")" == 700 ]]
    [[ "$(stat -c '%a' "$diagnostics/services.log")" == 600 ]]
    grep -Fq 'candidate unhealthy' "$diagnostics/containers.log"
    if [[ "$SCENARIO" == log-timeout ]]; then
        grep -Fq 'injected log collection timeout' "$diagnostics/services.log"
    else
        grep -Fq 'original candidate startup error' "$diagnostics/services.log"
    fi
    [[ "$(grep -c ' up ' "$TRACE")" == 1 ]]
    [[ "$(grep -c ' down ' "$TRACE")" == 2 ]]
    if [[ "$SCENARIO" == stop-error ]]; then
        test -f "$PENDING"
        grep -Fq 'Unable to confirm that the ZenPTT Compose project stopped' "$deployment/installer.log"
    else
        test ! -e "$PENDING"
        [[ "$(tail -n 1 "$TRACE")" == 'ps -q --filter label=com.docker.compose.project=zenptt' ]]
    fi
    printf '%s: original failure and private diagnostics retained after failed activation\n' "$SCENARIO"
)

pull_failure_case() (
    local SCENARIO=pull-error
    export SCENARIO
    local deployment="$work/pull-error" result
    mkdir -p "$deployment/runtime" "$deployment/.staging.Abc123"
    tr -d '\r' <"$SOURCE" >"$deployment/install-update.sh"
    printf 'ZENPTT_DOMAIN=ptt.test\n' >"$deployment/server.env"
    touch "$deployment/runtime/old-marker"
    # shellcheck source=/dev/null
    source "$deployment/install-update.sh"
    staging_dir="$deployment/.staging.Abc123"
    attempt="$SCENARIO"
    : >"$TRACE"
    set +e
    (deploy) >"$deployment/installer.log" 2>&1
    result=$?
    set -e
    [[ "$result" == 27 ]]
    test -f "$deployment/runtime/old-marker"
    if grep -Eq ' up | build | down ' "$TRACE"; then
        printf 'Unexpected activation after pull failure\n' >&2
        exit 1
    fi
    printf 'pull-error: active runtime preserved before activation\n'
)

# Overrides called through deploy in the sourced installer.
# shellcheck disable=SC2034,SC2317
state_failure_case() (
    local SCENARIO=state-error deployment="$work/state-error"
    export SCENARIO
    mkdir -p "$deployment/.staging.Abc123" "$deployment/state"
    tr -d '\r' <"$SOURCE" >"$deployment/install-update.sh"
    printf 'ZENPTT_DOMAIN=ptt.test\n' >"$deployment/server.env"
    cp "$deployment/server.env" "$deployment/.staging.Abc123/server.env"
    touch "$deployment/.staging.Abc123/candidate-marker" "$deployment/.staging.Abc123/compose.yaml"
    # shellcheck source=/dev/null
    source "$deployment/install-update.sh"
    staging_dir="$deployment/.staging.Abc123"
    attempt="$SCENARIO"
    printf 'APK_VERSION_CODE=2\n' >"$APPLIED"
    cp "$APPLIED" "$deployment/original-state"
    printf 'APK_VERSION_CODE=3\n' >"$staging_dir/bundle-manifest.env"
    wait_for_local_runtime() { return 0; }
    wait_for_public_runtime() { return 0; }
    mv() {
        [[ "$*" != *" $APPLIED" ]] || return 73
        command mv "$@"
    }
    : >"$TRACE"
    local status=0
    (deploy) >"$deployment/installer.log" 2>&1 || status=$?
    [[ "$status" == 73 ]]
    cmp "$deployment/original-state" "$APPLIED"
    test ! -e "$PENDING"
    [[ "$(grep -c ' down ' "$TRACE")" == 2 ]]
)


permission_case
activation_failure_case complete
activation_failure_case log-error
activation_failure_case log-timeout
activation_failure_case stop-error

pull_failure_case

state_failure_case
