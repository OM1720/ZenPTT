#!/usr/bin/env bash
set -Eeuo pipefail

mkdir -p /fixture-bin /runtime
export PATH="/fixture-bin:$PATH"
tr -d '\r' </source/collect-logs.sh >/runtime/collect-logs.sh
touch /runtime/compose.yaml /runtime/server.env /runtime/bundle-manifest.env
cat >/fixture-bin/docker <<'MOCK'
#!/bin/bash
set -eu
if [[ "$*" == "compose version" ]]; then exit 0; fi
[[ "$PWD" == /runtime && "$*" == "compose --env-file server.env exec -T zenptt-server python -m app.diagnostic_export" ]]
printf '\000\377diagnostic bundle\000'
MOCK
cat >/fixture-bin/python3 <<'MOCK'
#!/bin/bash
set -eu
[[ "$PWD" == /runtime && "$*" == "server/app/diagnostic_collect.py status" ]]
printf '%s\n' '{"usedBytes":123}'
MOCK
chmod +x /fixture-bin/docker /fixture-bin/python3
printf '\000\377diagnostic bundle\000' >/expected
bash /runtime/collect-logs.sh export >/actual
cmp /expected /actual
bash /runtime/collect-logs.sh >/actual
cmp /expected /actual
test "$(bash /runtime/collect-logs.sh status)" = '{"usedBytes":123}'
test ! -e /support
