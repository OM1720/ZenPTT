#!/usr/bin/env bash
set -Eeuo pipefail

# Execute the real collector with file fixtures, without a Docker socket or services.
mkdir -p /fixture-bin /data/diagnostics /review
cat >/fixture-bin/docker <<'EOF'
#!/usr/bin/env bash
set -Eeuo pipefail
if [[ "$1" == compose ]]; then
    case "${*:2}" in
        version) printf 'fixture compose\n' ;;
        '--env-file server.env ps -aq zenptt-server') printf 'fixture-server\n' ;;
        '--env-file server.env ps --all') printf 'fixture-server running\n' ;;
        '--env-file server.env logs '*) printf 'fixture log\n' ;;
        *) exit 2 ;;
    esac
elif [[ "$1" == exec ]]; then
    shift 2
    exec "$@"
elif [[ "$1" == cp ]]; then
    if [[ "$SCENARIO" == copy-failure ]]; then
        cp /data/diagnostics/a.json "$3/"
        exit 1
    fi
    if [[ "$SCENARIO" == disappearing ]]; then
        cp /data/diagnostics/*.json "$3/"
        rm /data/diagnostics/b.json
        exit 0
    fi
    cp -a /data/diagnostics/. "$3/"
else
    exit 2
fi
EOF
cat >/fixture-bin/wc <<'EOF'
#!/bin/sh
if [ "$SCENARIO" = inventory-failure ]; then
    echo 'injected wc failure' >&2
    exit 1
fi
exec /usr/bin/wc "$@"
EOF
cat >/fixture-bin/sort <<'EOF'
#!/bin/sh
if [ "$SCENARIO" = sort-failure ]; then
    echo 'injected sort failure' >&2
    exit 1
fi
exec /usr/bin/sort "$@"
EOF
chmod +x /fixture-bin/docker /fixture-bin/wc /fixture-bin/sort
export PATH="/fixture-bin:$PATH"
printf '{}\n' >/data/diagnostics/a.json
printf '{"b":1}\n' >/data/diagnostics/b.json
touch /data/diagnostics/.client-diagnostics-enabled

for SCENARIO in stable copy-failure inventory-failure sort-failure disappearing; do
    export SCENARIO
    printf '{"b":1}\n' >/data/diagnostics/b.json
    runtime="/review/$SCENARIO/runtime"
    extracted="/review/$SCENARIO/extracted"
    mkdir -p "$runtime" "$extracted"
    tr -d '\r' </source/collect-logs.sh >"$runtime/collect-logs.sh"
    touch "$runtime/compose.yaml" "$runtime/server.env"
    printf 'APK_VERSION_NAME=fixture\n' >"$runtime/bundle-manifest.env"
    bash "$runtime/collect-logs.sh"
    archive="/review/$SCENARIO/support/zenptt-support-latest.tar.gz"
    tar -xzf "$archive" -C "$extracted"
    expected=incomplete
    [[ "$SCENARIO" != stable ]] || expected=complete
    grep -q "^Diagnostics collection: $expected (" "$extracted/summary.txt"
    test -s "$extracted/server.log"
    test -s "$extracted/caddy.log"
    test -s "$extracted/echo-supervisor.log"
    test -f "$extracted/diagnostics/a.json"
    test ! -e "$extracted/diagnostics/.client-diagnostics-enabled"
    if [[ "$SCENARIO" == stable ]]; then
        printf 'a.json 3\nb.json 8\n' >/review/expected.txt
        for name in before after copied; do
            cmp /review/expected.txt "$extracted/diagnostics-$name.txt"
        done
    fi
    cp "$archive" "/results/$SCENARIO.tar.gz"
    printf '%s: %s, logs preserved\n' "$SCENARIO" "$expected"
done

# Matching inventories alone must not certify a wrong file size.
for name in before after copied; do
    printf 'a.json 300\nb.json 8\n' >"/review/stable/extracted/diagnostics-$name.txt"
done
tar -C /review/stable/extracted -czf /results/wrong-size.tar.gz .
printf 'All collector fixtures passed\n'
