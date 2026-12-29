#!/usr/bin/env bash
# Run only in a disposable Ubuntu systemd host with its own Docker daemon and /opt/zenptt.
set -Eeuo pipefail

FIXTURE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
readonly FIXTURE_DIR
readonly DEPLOYMENT=/opt/zenptt
readonly IMAGE=ubuntu:24.04@sha256:4fbb8e6a8395de5a7550b33509421a2bafbc0aab6c06ba2cef9ebffbc7092d90

if [[ "${1:-}" == scenario ]]; then
    # shellcheck source=/dev/null
    source "$DEPLOYMENT/install-update.sh"
    acquire_install_lock
    attempt="$2"
    staging_dir="$(mktemp -d "$DEPLOYMENT/.staging.XXXXXX")"
    cp "$DEPLOYMENT/fixture-compose.yaml" "$staging_dir/compose.yaml"
    touch "$staging_dir/server.env"
    printf 'APK_VERSION_CODE=2\n' >"$staging_dir/bundle-manifest.env"
    # shellcheck disable=SC2034
    scenario="$3"
    # shellcheck disable=SC2317
    wait_for_local_runtime() {
        test -n "$(docker ps -q --filter label=com.docker.compose.project=zenptt)" || return 1
        touch "$DEPLOYMENT/$attempt.ready" || return 1
        if [[ "$scenario" == hold ]]; then sleep infinity; fi
    }
    # shellcheck disable=SC2317
    wait_for_public_runtime() { return 0; }
    if [[ "$3" == preflight ]]; then
        touch "$DEPLOYMENT/$attempt.ready"
        sleep infinity
    fi
    if [[ "$3" == after-commit ]]; then
        activate ptt.test
        touch "$DEPLOYMENT/$attempt.committed"
        sleep infinity
    fi
    activate ptt.test
    finish_activation 0
    exit
fi

[[ "$(cat /proc/1/comm)" == systemd && -s /opt/zenptt/install-update.sh ]]
[[ ! -e "$DEPLOYMENT/runtime" && ! -e "$DEPLOYMENT/state" ]]
[[ -z "$(docker ps -aq --filter label=com.docker.compose.project=zenptt)" ]]
docker info >/dev/null
docker pull "$IMAGE"
docker volume create zenptt-installation-control >/dev/null
cat >"$DEPLOYMENT/fixture-compose.yaml" <<EOF
name: zenptt
services:
  zenptt-server:
    image: $IMAGE
    command: sleep infinity
    volumes:
      - control:/control
volumes:
  control:
    external: true
    name: zenptt-installation-control
EOF
mkdir -p "$DEPLOYMENT/runtime" "$DEPLOYMENT/state"
cp "$DEPLOYMENT/fixture-compose.yaml" "$DEPLOYMENT/runtime/compose.yaml"
touch "$DEPLOYMENT/runtime/server.env"
printf 'APK_VERSION_CODE=1\n' >"$DEPLOYMENT/state/last-applied-bundle.env"
docker compose --project-directory "$DEPLOYMENT/runtime" up -d
docker compose --project-directory "$DEPLOYMENT/runtime" exec -T zenptt-server touch /control/preserved
baseline="$(docker ps -q --filter label=com.docker.compose.project=zenptt)"

wait_for() {
    for _ in $(seq 1 100); do
        if "$@"; then return 0; fi
        sleep 0.2
    done
    printf 'Condition did not become true: %s\n' "$*" >&2
    return 1
}

failed() { [[ "$(systemctl show "$1" -p ActiveState --value)" == failed ]]; }
start() {
    local id="$1" limit="$2" scenario="$3"
    systemd-run --unit="zenptt-test-$id" --property="RuntimeMaxSec=$limit" \
        --property=TimeoutStopSec=115 \
        --property="ExecStopPost=/usr/bin/bash /opt/zenptt/install-update.sh --finalize $id" \
        /usr/bin/bash "$FIXTURE_DIR/test-install-update-systemd.sh" scenario "$id" "$scenario"
}
assert_stopped() {
    [[ -z "$(docker ps -q --filter label=com.docker.compose.project=zenptt)" ]]
    [[ ! -e "$DEPLOYMENT/state/activation.pending" ]]
    grep -Fxq 'APK_VERSION_CODE=1' "$DEPLOYMENT/state/last-applied-bundle.env"
}

start preflight 4 preflight
wait_for test -f "$DEPLOYMENT/preflight.ready"
wait_for failed zenptt-test-preflight
[[ "$(docker ps -q --filter label=com.docker.compose.project=zenptt)" == "$baseline" ]]
[[ ! -e "$DEPLOYMENT/state/activation.pending" ]]

start killed 60 hold
wait_for test -f "$DEPLOYMENT/killed.ready"
if (cd "$DEPLOYMENT" && bash ./install-update.sh) >"$DEPLOYMENT/competing.log" 2>&1; then
    printf 'Competing manual command unexpectedly succeeded\n' >&2
    exit 1
fi
grep -Fq 'Another ZenPTT installation owns the lock' "$DEPLOYMENT/competing.log"
[[ -n "$(docker ps -q --filter label=com.docker.compose.project=zenptt)" ]]
systemctl kill --kill-whom=main --signal=KILL zenptt-test-killed
wait_for failed zenptt-test-killed
assert_stopped
grep -El 'killed/(KILL|9)' "$DEPLOYMENT"/failed-diagnostics.*/activation-exit-code.txt

job="$DEPLOYMENT/.deliveries/timed"
mkdir -p "$job"
cp "$FIXTURE_DIR/install-stand-delivery.py" "$job/"
touch "$job/SHA256SUMS"
systemd-run --unit=zenptt-test-timed --property=RuntimeMaxSec=8 --property=TimeoutStopSec=115 \
    --property="ExecStopPost=/usr/bin/python3 -B $job/install-stand-delivery.py --finalize" \
    /usr/bin/bash "$FIXTURE_DIR/test-install-update-systemd.sh" scenario timed hold
wait_for test -f "$DEPLOYMENT/timed.ready"
wait_for failed zenptt-test-timed
[[ "$(systemctl show zenptt-test-timed -p Result --value)" == timeout ]]
assert_stopped
python3 - "$job" <<'PYTEST'
import json
from pathlib import Path
import sys
job = Path(sys.argv[1])
result = json.loads((job / "result.json").read_bytes())
assert result["status"] == "failed"
assert result["finalizer"]["service_result"] == "timeout"
assert result["finalizer"]["cleanup_exit"] == 0
PYTEST
grep -rl 'timeout/'  "$DEPLOYMENT"/failed-diagnostics.*/activation-exit-code.txt

start committed 60 after-commit
wait_for test -f "$DEPLOYMENT/committed.committed"
systemctl kill --kill-whom=main --signal=KILL zenptt-test-committed
wait_for failed zenptt-test-committed
[[ ! -e "$DEPLOYMENT/state/activation.pending" ]]
grep -Fxq 'ZENPTT_ACTIVATION_ID=committed' "$DEPLOYMENT/state/last-applied-bundle.env"
docker compose --project-directory "$DEPLOYMENT/runtime" exec -T zenptt-server test -f /control/preserved
printf 'Systemd timeout, SIGKILL, concurrency and committed activation checks passed\n'
