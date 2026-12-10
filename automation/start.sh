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
    seed_pid=""
    trap 'if [ -n "$seed_pid" ]; then kill "$seed_pid" 2>/dev/null || :; fi; rm -rf "$scratch"' EXIT
    N8N_PORT=15678 N8N_LISTEN_ADDRESS=127.0.0.1 n8n start &
    seed_pid=$!
    node -e 'const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
      (async () => {
        for (let attempt = 0; attempt < 45; attempt++) {
          try {
            const response = await fetch("http://127.0.0.1:15678/healthz/readiness");
            if (response.ok) return;
          } catch {}
          await wait(1000);
        }
        process.exitCode = 1;
      })();'
    kill -TERM "$seed_pid"
    wait "$seed_pid" || :
    seed_pid=""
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
