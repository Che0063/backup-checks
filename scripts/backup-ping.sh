#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 2 ]]; then
  echo "usage: $0 <job-slug> <start|success|fail> [message-file]" >&2
  exit 2
fi

MONITOR_URL="${BACKUP_COALESCER_URL:?set BACKUP_COALESCER_URL, e.g. http://10.0.0.50:8080}"
TOKEN="${BACKUP_COALESCER_TOKEN:?set BACKUP_COALESCER_TOKEN}"
JOB="$1"
ACTION="$2"
MESSAGE_FILE="${3:-}"

endpoint="${MONITOR_URL%/}/api/ping/${JOB}/${ACTION}?token=${TOKEN}"

if [[ -n "$MESSAGE_FILE" && -f "$MESSAGE_FILE" ]]; then
  curl -fsS -X POST "$endpoint" --data-binary "@${MESSAGE_FILE}" >/dev/null
else
  curl -fsS "$endpoint" >/dev/null
fi
