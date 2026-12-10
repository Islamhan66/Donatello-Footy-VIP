#!/bin/sh
set -eu
data="${N8N_USER_FOLDER:-/home/node}/.n8n"
if [ "$(id -u)" = 0 ]; then
    mkdir -p "$data"
    chown -R node:node "$data"
    exec su -s /bin/sh node -c 'exec /bin/sh /opt/footy/start.sh'
fi
marker="$data/donatello-schedule"
revision="$(sha256sum /opt/footy/n8n-workflow.json | cut -d ' ' -f 1):${ACTIVATE_WORKFLOW:-0}"
mkdir -p "$data"
if [ ! -f "$marker" ] || [ "$(cat "$marker")" != "$revision" ]; then
    scratch="$(mktemp -d)"
    trap 'rm -rf "$scratch"' EXIT
    node /opt/footy/bootstrap.cjs "$scratch"
    n8n import:credentials --input="$scratch/credentials.json"
    n8n import:workflow --input="$scratch/workflow.json"
    if [ "${ACTIVATE_WORKFLOW:-0}" = 1 ]; then
        n8n publish:workflow --id=DonatelloVipJobs
    fi
    printf '%s' "$revision" > "$marker"
    rm -rf "$scratch"
    trap - EXIT
fi
exec n8n start
