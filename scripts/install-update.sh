#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
readonly SCRIPT_DIR
readonly ARCHIVE="$SCRIPT_DIR/zenptt-server.zip"
readonly APK="$SCRIPT_DIR/zenptt.apk"
readonly SERVER_ENV="$SCRIPT_DIR/server.env"
readonly RUNTIME_DIR="$SCRIPT_DIR/runtime"
readonly STATE_DIR="$SCRIPT_DIR/state"
readonly LOCK_FILE="$SCRIPT_DIR/.install.lock"
readonly PENDING="$STATE_DIR/activation.pending"
readonly APPLIED="$STATE_DIR/last-applied-bundle.env"
readonly INSTALL_TIMEOUT_SECONDS=1800
readonly DIAGNOSTIC_TIMEOUT_SECONDS=15

staging_dir=""
applied_tmp=""
activation_tmp=""
attempt=""

log() {
    printf '[ZenPTT] %s\n' "$*"
}

fail() {
    printf '[ZenPTT] ERROR: %s\n' "$*" >&2
    exit 1
}

cleanup() {
    [[ -z "$applied_tmp" ]] || rm -f -- "$applied_tmp"
    [[ -z "$activation_tmp" ]] || rm -f -- "$activation_tmp"
    if [[ -n "$staging_dir" && -d "$staging_dir" && ! -e "$PENDING" ]]; then
        rm -rf -- "$staging_dir"
    fi
}
trap cleanup EXIT

env_value() {
    local file="$1"
    local key="$2"
    awk -F= -v wanted="$key" '$1 == wanted { value = substr($0, index($0, "=") + 1); count++ } END { if (count == 1) print value }' "$file" |
        tr -d '\r'
}

require_host() {
    [[ "$(id -u)" -eq 0 ]] || fail "Run this script with sudo."
    [[ "$SCRIPT_DIR" != "/" ]] || fail "The installation directory cannot be /."

    [[ -r /etc/os-release ]] || fail "Unable to identify the operating system."
    # shellcheck disable=SC1091
    . /etc/os-release
    [[ "${ID:-}" == "ubuntu" && "${VERSION_ID:-}" == "24.04" ]] ||
        fail "Ubuntu 24.04 LTS is required."
}

validate_inputs() {
    [[ -f "$ARCHIVE" ]] || fail "Missing zenptt-server.zip."
    [[ -f "$APK" ]] || fail "Missing zenptt.apk."
    [[ -f "$SERVER_ENV" ]] || fail "Missing server.env."

    local first_line domain env_file http_port https_port
    first_line="$(head -n 1 "$SERVER_ENV" | tr -d '\r')"
    [[ "$first_line" == ZENPTT_DOMAIN=* ]] ||
        fail "ZENPTT_DOMAIN must be the first line of server.env."

    domain="${first_line#ZENPTT_DOMAIN=}"
    [[ "$domain" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ && "$domain" == *.* ]] ||
        fail "ZENPTT_DOMAIN must contain a valid DNS name."
    case "$domain" in
        example.com|*.example.com) fail "Replace the example DNS name in server.env before installation." ;;
    esac

    env_file="$(env_value "$SERVER_ENV" ZENPTT_ENV_FILE)"
    http_port="$(env_value "$SERVER_ENV" ZENPTT_HTTP_PORT)"
    https_port="$(env_value "$SERVER_ENV" ZENPTT_HTTPS_PORT)"
    [[ "$env_file" == "server.env" ]] || fail "ZENPTT_ENV_FILE must be server.env."
    [[ "$http_port" == "80" ]] || fail "ZENPTT_HTTP_PORT must be 80."
    [[ "$https_port" == "443" ]] || fail "ZENPTT_HTTPS_PORT must be 443."

    if ! getent ahosts "$domain" >/dev/null 2>&1; then
        fail "DNS name $domain does not resolve yet."
    fi
}

install_base_tools() {
    if command -v curl >/dev/null && command -v unzip >/dev/null && command -v python3 >/dev/null; then
        return
    fi
    log "Installing required system tools..."
    export DEBIAN_FRONTEND=noninteractive
    apt-get update
    apt-get install -y ca-certificates curl unzip python3
}

install_docker() {
    if command -v docker >/dev/null && docker compose version >/dev/null 2>&1; then
        systemctl enable --now docker
        return
    fi

    log "Installing Docker Engine and Docker Compose..."
    export DEBIAN_FRONTEND=noninteractive
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    chmod a+r /etc/apt/keyrings/docker.asc

    local architecture codename
    architecture="$(dpkg --print-architecture)"
    codename="${UBUNTU_CODENAME:-$VERSION_CODENAME}"
    printf '%s\n' \
        'Types: deb' \
        'URIs: https://download.docker.com/linux/ubuntu' \
        "Suites: $codename" \
        'Components: stable' \
        "Architectures: $architecture" \
        'Signed-By: /etc/apt/keyrings/docker.asc' \
        >/etc/apt/sources.list.d/docker.sources

    apt-get update
    apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
    systemctl enable --now docker
    docker compose version >/dev/null
}

validate_archive_paths() {
    local entry
    while IFS= read -r entry; do
        entry="${entry//$'\r'/}"
        [[ -n "$entry" ]] || continue
        case "/$entry/" in
            *"/../"*|*"/./"*|*"\\"*) fail "Unsafe path in zenptt-server.zip: $entry" ;;
        esac
        [[ "$entry" != /* ]] || fail "Absolute path in zenptt-server.zip: $entry"
        case "$entry" in
            server/releases/*.apk)
                fail "APK files must be delivered separately as zenptt.apk."
                ;;
            */qrz_bot.py|qrz_bot.py|*/QRZ.pcm|QRZ.pcm|headless/compose.yaml|examples/qrz_bot/*)
                fail "QRZ example files are not allowed in zenptt-server.zip: $entry"
                ;;
        esac
    done < <(unzip -Z1 "$ARCHIVE")
}

validate_bundle() {
    log "Validating deployment files..."
    unzip -tq "$ARCHIVE" >/dev/null || fail "zenptt-server.zip is damaged."
    validate_archive_paths

    staging_dir="$(mktemp -d "$SCRIPT_DIR/.staging.XXXXXX")"
    # Windows ZIP entries inherit the caller's mask; the runtime is read by UID 10001.
    (umask 022; unzip -q "$ARCHIVE" -d "$staging_dir")

    local manifest="$staging_dir/bundle-manifest.env"
    local release="$staging_dir/server/releases/release.json"
    [[ -f "$staging_dir/compose.yaml" ]] || fail "compose.yaml is missing from the archive."
    [[ -f "$staging_dir/Caddyfile" ]] || fail "Caddyfile is missing from the archive."
    [[ ! -e "$staging_dir/caddy" ]] || fail "Custom Caddy payload is not supported."
    [[ -f "$staging_dir/index.html" ]] || fail "index.html is missing from the archive."
    [[ -s "$staging_dir/web/dist/index.html" ]] || fail "Web client is missing from the archive."
    local web_asset
    [[ -s "$staging_dir/web/dist/manifest.webmanifest" ]] || fail "Web app manifest is missing from the archive."
    for web_asset in apple-touch-icon.png zenptt-192.png zenptt-512.png; do
        [[ -s "$staging_dir/web/dist/icons/$web_asset" ]] || fail "Web app icon is missing: $web_asset"
    done
    for web_asset in OPUS-LICENSE.txt ICONS-LICENSE.txt THIRD-PARTY-NOTICES.txt; do
        [[ -s "$staging_dir/web/dist/licenses/$web_asset" ]] || fail "Web license is missing: $web_asset"
    done
    for web_asset in js css wasm; do
        compgen -G "$staging_dir/web/dist/assets/*.$web_asset" >/dev/null || fail "Web $web_asset asset is missing."
    done
    [[ -f "$staging_dir/collect-logs.sh" ]] || fail "collect-logs.sh is missing from the archive."
    [[ -f "$staging_dir/server/Dockerfile" ]] || fail "Server Dockerfile is missing from the archive."
    [[ -f "$staging_dir/headless/Dockerfile" ]] || fail "Headless Dockerfile is missing from the archive."
    [[ -f "$staging_dir/headless/src/zenptt_headless/echo_supervisor.py" ]] ||
        fail "Echo supervisor is missing from the archive."
    [[ -f "$manifest" ]] || fail "bundle-manifest.env is missing from the archive."
    [[ -f "$release" ]] || fail "APK release metadata is missing from the archive."

    local schema manifest_domain configured_domain version_code version_name expected_hash expected_size actual_hash actual_size
    if grep -q '^ZENPTT_ACTIVATION_ID=' "$manifest"; then
        fail "The bundle manifest contains installer-owned activation state."
    fi
    schema="$(env_value "$manifest" BUNDLE_SCHEMA_VERSION)"
    manifest_domain="$(env_value "$manifest" ZENPTT_DOMAIN)"
    configured_domain="$(env_value "$SERVER_ENV" ZENPTT_DOMAIN)"
    version_code="$(env_value "$manifest" APK_VERSION_CODE)"
    version_name="$(env_value "$manifest" APK_VERSION_NAME)"
    expected_hash="$(env_value "$manifest" APK_SHA256)"
    expected_size="$(env_value "$manifest" APK_SIZE_BYTES)"

    [[ "$schema" == "1" ]] || fail "Unsupported bundle manifest version."
    [[ "$manifest_domain" == "$configured_domain" ]] ||
        fail "server.env DNS name does not match the APK bundle. Rebuild the hosting package."
    [[ "$version_code" =~ ^[1-9][0-9]*$ ]] || fail "Invalid APK version code in the bundle."
    [[ "$version_name" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "Invalid APK version name in the bundle."
    [[ "$expected_hash" =~ ^[0-9a-f]{64}$ ]] || fail "Invalid APK hash in the bundle."
    [[ "$expected_size" =~ ^[1-9][0-9]*$ ]] || fail "Invalid APK size in the bundle."

    actual_hash="$(sha256sum "$APK" | awk '{print $1}')"
    actual_size="$(stat -c '%s' "$APK")"
    [[ "$actual_hash" == "$expected_hash" ]] || fail "zenptt.apk belongs to another bundle."
    [[ "$actual_size" == "$expected_size" ]] || fail "zenptt.apk has an unexpected size."
    grep -Eq "\"sha256\"[[:space:]]*:[[:space:]]*\"$expected_hash\"" "$release" ||
        fail "APK metadata does not match the bundle manifest."
    grep -Eq "\"version_code\"[[:space:]]*:[[:space:]]*$version_code([,[:space:]]|$)" "$release" ||
        fail "APK version code does not match release metadata."
    grep -Eq "\"version_name\"[[:space:]]*:[[:space:]]*\"$version_name\"" "$release" ||
        fail "APK version name does not match release metadata."
    grep -Eq "\"size_bytes\"[[:space:]]*:[[:space:]]*$expected_size([,[:space:]]|$)" "$release" ||
        fail "APK size does not match release metadata."

    local installed_manifest
    local installed_version retained="$RUNTIME_DIR/server/releases/zenptt-$version_code.apk"
    for installed_manifest in "$APPLIED" "$RUNTIME_DIR/bundle-manifest.env"; do
        [[ -f "$installed_manifest" ]] || continue
        installed_version="$(env_value "$installed_manifest" APK_VERSION_CODE)"
        [[ "$installed_version" =~ ^[1-9][0-9]*$ ]] || fail "Invalid installed APK version code."
        printf '%s\n' "$installed_version" "$version_code" | LC_ALL=C sort -n -C ||
            fail "Candidate APK is older than the installed release."
        if [[ "$installed_version" == "$version_code" ]]; then
            [[ "$(env_value "$installed_manifest" APK_SHA256)" == "$expected_hash" ]] ||
                fail "versionCode $version_code already exists with different APK bytes. Publish a higher versionCode."
        fi
    done
    if [[ -f "$retained" ]]; then
        cmp -s -- "$retained" "$APK" ||
            fail "versionCode $version_code already exists with different APK bytes. Publish a higher versionCode."
    fi
    install -m 0644 "$APK" "$staging_dir/server/releases/zenptt-$version_code.apk"
    install -m 0600 "$SERVER_ENV" "$staging_dir/server.env"
}

wait_for_local_runtime() {
    local manifest="$RUNTIME_DIR/bundle-manifest.env"
    local version_code version_name expected_hash expected_size
    version_code="$(env_value "$manifest" APK_VERSION_CODE)"
    version_name="$(env_value "$manifest" APK_VERSION_NAME)"
    expected_hash="$(env_value "$manifest" APK_SHA256)"
    expected_size="$(env_value "$manifest" APK_SIZE_BYTES)"

    for _ in $(seq 1 30); do
        if (
            cd "$RUNTIME_DIR"
            [[ "$(docker compose --env-file server.env ps --status running --services echo-supervisor)" == "echo-supervisor" ]] || exit 1
            docker compose --env-file server.env exec -T zenptt-server \
                python -c 'import hashlib,json,pathlib,sys,urllib.request
health=json.load(urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=2))
release=json.load(urllib.request.urlopen("http://127.0.0.1:8000/app/latest", timeout=2))
apk=pathlib.Path(f"/data/releases/zenptt-{sys.argv[1]}.apk")
assert health == {"status": "ok"}
echo=json.load(urllib.request.urlopen("http://127.0.0.1:8000/internal/echo/status", timeout=2))
assert echo["status"] == "ready" and echo["controller_connected"] is True
assert release["version_code"] == int(sys.argv[1])
assert release["version_name"] == sys.argv[2]
assert release["sha256"] == sys.argv[3]
assert release["size_bytes"] == int(sys.argv[4])
assert apk.stat().st_size == int(sys.argv[4])
assert hashlib.sha256(apk.read_bytes()).hexdigest() == sys.argv[3]' \
                "$version_code" "$version_name" "$expected_hash" "$expected_size"
        ) >/dev/null 2>&1; then
            return 0
        fi
        sleep 2
    done
    return 1
}

release_json_matches_manifest() {
    local response="$1"
    local manifest="$2"
    local version_code version_name expected_hash expected_size
    version_code="$(env_value "$manifest" APK_VERSION_CODE)"
    version_name="$(env_value "$manifest" APK_VERSION_NAME)"
    expected_hash="$(env_value "$manifest" APK_SHA256)"
    expected_size="$(env_value "$manifest" APK_SIZE_BYTES)"

    grep -Eq "\"version_code\"[[:space:]]*:[[:space:]]*$version_code([,}])" <<<"$response" &&
        grep -Fq "\"version_name\":\"$version_name\"" <<<"$response" &&
        grep -Fq "\"sha256\":\"$expected_hash\"" <<<"$response" &&
        grep -Eq "\"size_bytes\"[[:space:]]*:[[:space:]]*$expected_size([,}])" <<<"$response"
}

verify_web_runtime() {
    local domain="$1" asset relative downloaded
    [[ -s "$RUNTIME_DIR/web/dist/index.html" ]] || return 1
    downloaded="$(mktemp)"
    while IFS= read -r -d '' asset; do
        relative="${asset#"$RUNTIME_DIR/web/dist/"}"
        if ! curl -fsS --max-time 10 "https://$domain/web/$relative" -o "$downloaded" || ! cmp -s "$asset" "$downloaded"; then
            rm -f -- "$downloaded"
            return 1
        fi
    done < <(find "$RUNTIME_DIR/web/dist" -type f -print0)
    rm -f -- "$downloaded"
}

wait_for_public_runtime() {
    local domain="$1"
    local health release
    for _ in $(seq 1 60); do
        health="$(curl -fsS --max-time 5 "https://$domain/health" 2>/dev/null || true)"
        release="$(curl -fsS --max-time 5 "https://$domain/app/latest" 2>/dev/null || true)"
        if grep -Fq '"status":"ok"' <<<"$health" &&
            release_json_matches_manifest "$release" "$RUNTIME_DIR/bundle-manifest.env" &&
            verify_web_runtime "$domain"; then
            return 0
        fi
        sleep 2
    done
    return 1
}

collect_failed_runtime() (
    umask 077
    local activation_status="$1" compose_dir="$2" diagnostic_dir collection_status=0
    diagnostic_dir="$(mktemp -d "$SCRIPT_DIR/failed-diagnostics.XXXXXX")" || return 1
    printf '%s\n' "$activation_status" >"$diagnostic_dir/activation-exit-code.txt" || return 1
    cd "$compose_dir" || return 1
    timeout --kill-after=5s "$DIAGNOSTIC_TIMEOUT_SECONDS" \
        docker compose --env-file server.env ps --all \
        >"$diagnostic_dir/containers.log" 2>&1 || collection_status=1
    timeout --kill-after=5s "$DIAGNOSTIC_TIMEOUT_SECONDS" \
        docker compose --env-file server.env logs --no-color --timestamps --tail 200 \
        zenptt-server echo-supervisor caddy \
        >"$diagnostic_dir/services.log" 2>&1 || collection_status=1
    printf '%s\n' "$collection_status" >"$diagnostic_dir/collection-exit-code.txt" || return 1
    log "Failed-runtime diagnostics: $diagnostic_dir (collection status $collection_status)"
    return "$collection_status"
)

stop_project() (
    cd "$1" || return 1
    timeout --kill-after=5s 30 docker compose --env-file server.env down --remove-orphans || return $?
    local running
    running="$(docker ps -q --filter label=com.docker.compose.project=zenptt)" &&
        [[ -z "$running" ]]
)

record_activation() {
    mkdir -p -- "$STATE_DIR" || return $?
    activation_tmp="$(mktemp "$STATE_DIR/.activation.XXXXXX")" || return $?
    printf '%s\n%s\n' "$attempt" "${staging_dir##*/}" >"$activation_tmp" || return $?
    mv -T -- "$activation_tmp" "$PENDING" || return $?
    activation_tmp=""
}

record_applied() {
    applied_tmp="$(mktemp "$STATE_DIR/.last-applied.XXXXXX")" || return $?
    cat -- "$RUNTIME_DIR/bundle-manifest.env" >"$applied_tmp" || return $?
    printf '\nZENPTT_ACTIVATION_ID=%s\n' "$attempt" >>"$applied_tmp" || return $?
    chmod 0644 "$applied_tmp" || return $?
    mv -T -- "$applied_tmp" "$APPLIED" || return $?
    applied_tmp=""
}

finish_activation() {
    local status="$1" owner stage compose_source="$RUNTIME_DIR"
    local -a pending
    [[ -f "$PENDING" ]] || return 0
    mapfile -t pending <"$PENDING" || return $?
    owner="${pending[0]:-}"
    stage="${pending[1]:-}"
    [[ "$owner" == "$attempt" ]] || return 0
    [[ "$stage" =~ ^\.staging\.[[:alnum:]]{6}$ ]] || return 1
    if [[ -f "$APPLIED" && "$(env_value "$APPLIED" ZENPTT_ACTIVATION_ID)" == "$attempt" ]]; then
        rm -- "$PENDING"
        return $?
    fi
    if [[ ! -f "$compose_source/compose.yaml" || ! -r "$compose_source/server.env" ]]; then
        compose_source="$SCRIPT_DIR/$stage"
    fi
    if ! collect_failed_runtime "$status" "$compose_source"; then
        log "Failed-runtime diagnostic collection was incomplete."
    fi
    if ! stop_project "$compose_source"; then
        log "Unable to confirm that the ZenPTT Compose project stopped."
        return 1
    fi
    rm -rf -- "${SCRIPT_DIR:?}/${stage:?}" || return $?
    rm -- "$PENDING"
}

activate() {
    record_activation || return $?
    stop_project "$staging_dir" || return $?
    rm -rf -- "$RUNTIME_DIR" || return $?
    mv -T -- "$staging_dir" "$RUNTIME_DIR" || return $?
    staging_dir=""
    (
        cd "$RUNTIME_DIR" || exit $?
        docker compose --env-file server.env up -d --no-build --force-recreate --remove-orphans
    ) || return $?
    wait_for_local_runtime && wait_for_public_runtime "$1" && record_applied
}

deploy() {
    local domain
    domain="$(env_value "$SERVER_ENV" ZENPTT_DOMAIN)"

    (
        cd "$staging_dir"
        docker compose --env-file server.env config --quiet
    ) || return $?

    log "Building the server image..."
    (
        cd "$staging_dir"
        local caddy_image
        # --images also includes dependency images; select the normalized service block.
        caddy_image="$(docker compose --env-file server.env config caddy | awk '
            /^  caddy:$/ { selected=1; next }
            selected && /^  [^ ]/ { selected=0 }
            selected && /^    image: / { print $2 }
            selected && /^    build:/ { print "custom-build-not-supported" }
        ')"
        [[ "$caddy_image" =~ ^caddy:[^[:space:]]+@sha256:[a-f0-9]{64}$ ]] || fail "Caddy image must be pinned upstream."
        docker compose --env-file server.env pull caddy || exit $?
        docker compose --env-file server.env build zenptt-server echo-supervisor
    ) || return $?

    local status=0
    activate "$domain" || status=$?
    if [[ "$status" -ne 0 ]]; then
        finish_activation "$status" || log "The activation remains pending. Retry its cleanup."
        printf '[ZenPTT] ERROR: Activation failed (exit %s). See the installer log and failed-runtime diagnostics.\n' "$status" >&2
        return "$status"
    fi
    finish_activation 0 || return $?

    log "Installation/update completed successfully."
    log "Server address: wss://$domain"
    log "Health check: https://$domain/health"
    log "Logs: cd $RUNTIME_DIR && sudo docker compose --env-file server.env logs -f"
}

acquire_install_lock() {
    local inherited="${1:-}" wait_seconds="${2:-0}" lock_fd
    if [[ -n "$inherited" ]]; then
        [[ "$inherited" =~ ^[0-9]+$ && "$LOCK_FILE" -ef "/proc/$$/fd/$inherited" ]] ||
            fail "Invalid inherited installation lock."
        lock_fd="$inherited"
    else
        exec {lock_fd}>>"$LOCK_FILE"
    fi
    flock -w "$wait_seconds" "$lock_fd" || fail "Another ZenPTT installation owns the lock."
}

run_installation() {
    acquire_install_lock "${1:-}"
    [[ ! -e "$PENDING" ]] || fail "An earlier activation is pending cleanup."
    validate_inputs
    install_base_tools
    validate_bundle
    install_docker
    deploy
}

main() {
    require_host
    if [[ $# -eq 0 ]]; then
        attempt="manual-$(cat /proc/sys/kernel/random/uuid)"
        systemd-run --unit="zenptt-$attempt" --wait --pipe --collect \
            --working-directory="$SCRIPT_DIR" \
            --property="RuntimeMaxSec=$INSTALL_TIMEOUT_SECONDS" --property=TimeoutStopSec=120 \
            --property="ExecStopPost=/usr/bin/bash ./install-update.sh --finalize $attempt" \
            /usr/bin/bash ./install-update.sh --run "$attempt"
        return $?
    fi
    attempt="${2:-}"
    [[ "$attempt" =~ ^[a-z0-9][a-z0-9-]{0,80}$ ]] || fail "Invalid installation attempt identity."
    case "$1" in
        --run) run_installation "${3:-}" ;;
        --finalize)
            [[ -f "$PENDING" ]] || return 0
            acquire_install_lock "" 20
            finish_activation "${SERVICE_RESULT:-interrupted}/${EXIT_CODE:-unknown}/${EXIT_STATUS:-unknown}"
            ;;
        *) fail "Unknown installation mode." ;;
    esac
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
