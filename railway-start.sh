#!/usr/bin/env bash
set -euo pipefail
: "${TELEGRAM_API_ID:?Set TELEGRAM_API_ID in Railway Variables}"
: "${TELEGRAM_API_HASH:?Set TELEGRAM_API_HASH in Railway Variables}"
: "${BOT_TOKEN:?Keep the existing BOT_TOKEN in Railway Variables}"

export TELEGRAM_LOCAL_API_URL=http://127.0.0.1:8081
export TMPDIR=/data/bot-tmp
mkdir -p /data/telegram-bot-api/work /data/telegram-bot-api/tmp "$TMPDIR"

pids=()
stop_processes() {
    trap - EXIT
    if (("${#pids[@]}")); then
        kill -TERM "${pids[@]}" 2>/dev/null || true
        wait "${pids[@]}" 2>/dev/null || true
    fi
}
trap stop_processes EXIT
trap 'exit 0' TERM INT

telegram-bot-api --local --http-ip-address=127.0.0.1 --http-port=8081 \
    --dir=/data/telegram-bot-api/work --temp-dir=/data/telegram-bot-api/tmp &
pids+=("$!")

python - <<'PY'
import socket
import time

for _ in range(60):
    try:
        with socket.create_connection(("127.0.0.1", 8081), timeout=1):
            break
    except OSError:
        time.sleep(1)
else:
    raise SystemExit("Local Bot API did not start on port 8081.")
PY

python main.py &
pids+=("$!")
if wait -n "${pids[@]}"; then
    exit 1
else
    exit "$?"
fi
