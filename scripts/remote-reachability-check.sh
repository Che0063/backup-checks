#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 2 ]]; then
  echo "usage: $0 <job-slug> <host-or-tailscale-ip> [port]" >&2
  exit 2
fi

MONITOR_URL="${BACKUP_COALESCER_URL:?set BACKUP_COALESCER_URL, e.g. http://10.0.0.50:8080}"
TOKEN="${BACKUP_COALESCER_TOKEN:?set BACKUP_COALESCER_TOKEN}"
JOB="$1"
HOST="$2"
PORT="${3:-}"

log_file="$(mktemp)"
trap 'rm -f "$log_file"' EXIT

{
  echo "target: ${HOST}${PORT:+:${PORT}}"
  echo "checked: $(date -Is)"
} >"$log_file"

if [[ -n "$PORT" ]]; then
  if timeout 10 bash -c "cat < /dev/null > /dev/tcp/${HOST}/${PORT}" >>"$log_file" 2>&1; then
    curl -fsS -X POST "${MONITOR_URL%/}/api/ping/${JOB}/success?token=${TOKEN}" --data-binary "@${log_file}" >/dev/null
  else
    curl -fsS -X POST "${MONITOR_URL%/}/api/ping/${JOB}/fail?token=${TOKEN}" --data-binary "@${log_file}" >/dev/null
    exit 1
  fi
else
  if ping -c 3 -W 3 "$HOST" >>"$log_file" 2>&1; then
    curl -fsS -X POST "${MONITOR_URL%/}/api/ping/${JOB}/success?token=${TOKEN}" --data-binary "@${log_file}" >/dev/null
  else
    curl -fsS -X POST "${MONITOR_URL%/}/api/ping/${JOB}/fail?token=${TOKEN}" --data-binary "@${log_file}" >/dev/null
    exit 1
  fi
fi
