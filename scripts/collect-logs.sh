#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
readonly SCRIPT_DIR
fail() {
    printf '[ZenPTT] ERROR: %s\n' "$*" >&2
    exit 1
}

require_host() {
    [[ "$(id -u)" -eq 0 ]] || fail "Run this script with sudo."
    [[ -f "$SCRIPT_DIR/compose.yaml" ]] || fail "compose.yaml is missing from the runtime directory."
    [[ -f "$SCRIPT_DIR/server.env" ]] || fail "server.env is missing from the runtime directory."
    [[ -f "$SCRIPT_DIR/bundle-manifest.env" ]] || fail "bundle-manifest.env is missing from the runtime directory."
    command -v docker >/dev/null || fail "Docker is not installed."
    docker compose version >/dev/null 2>&1 || fail "Docker Compose is not installed."
}

main() {
    require_host
    case "${1:-}" in
        on|off|status|poll)
            [[ "$SCRIPT_DIR" =~ ^/[A-Za-z0-9._/-]+$ ]] || fail "Unsupported runtime path for systemd."
            command -v python3 >/dev/null || fail "Python 3 is required for operator control."
            if [[ "$1" == on ]]; then install_timer; fi
            cd "$SCRIPT_DIR"
            exec flock -w 120 /run/lock/zenptt-diagnostics.lock \
                python3 server/app/diagnostic_collect.py "$1"
            ;;
        export|'')
            cd "$SCRIPT_DIR"
            exec docker compose --env-file server.env exec -T zenptt-server python -m app.diagnostic_export
            ;;
        *) fail "Usage: collect-logs.sh [on|off|status|export]" ;;
    esac
}

install_timer() {
    local unit=/etc/systemd/system/zenptt-diagnostics
    printf '[Unit]\nDescription=Collect ZenPTT diagnostic logs\nAfter=docker.service\n\n[Service]\nType=oneshot\nExecStart=/usr/bin/bash %s/collect-logs.sh poll\nTimeoutStartSec=120\n' \
        "$SCRIPT_DIR" >"$unit.service"
    cat >"$unit.timer" <<'UNIT'
[Unit]
Description=Poll ZenPTT service logs

[Timer]
OnBootSec=15s
OnUnitInactiveSec=15s
AccuracySec=1s

[Install]
WantedBy=timers.target
UNIT
    systemctl daemon-reload
    systemctl enable --now zenptt-diagnostics.timer >&2
}

main "$@"
