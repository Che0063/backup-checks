#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 3 ]]; then
  echo "usage: $0 <job-slug> <marker-file> <max-age-seconds>" >&2
  exit 2
fi

MONITOR_URL="${BACKUP_COALESCER_URL:?set BACKUP_COALESCER_URL, e.g. http://10.0.0.50:8080}"
TOKEN="${BACKUP_COALESCER_TOKEN:?set BACKUP_COALESCER_TOKEN}"
JOB="$1"
MARKER_FILE="$2"
MAX_AGE_SECONDS="$3"

log_file="$(mktemp)"
trap 'rm -f "$log_file"' EXIT

if [[ ! -f "$MARKER_FILE" ]]; then
  echo "marker file missing: ${MARKER_FILE}" >"$log_file"
  curl -fsS -X POST "${MONITOR_URL%/}/api/ping/${JOB}/fail?token=${TOKEN}" --data-binary "@${log_file}" >/dev/null
  exit 1
fi

now="$(date +%s)"
mtime="$(stat -c %Y "$MARKER_FILE")"
age="$((now - mtime))"

{
  echo "marker: ${MARKER_FILE}"
  echo "modified: $(date -Is -d "@${mtime}")"
  echo "age_seconds: ${age}"
  echo "max_age_seconds: ${MAX_AGE_SECONDS}"
} >"$log_file"

if (( age <= MAX_AGE_SECONDS )); then
  curl -fsS -X POST "${MONITOR_URL%/}/api/ping/${JOB}/success?token=${TOKEN}" --data-binary "@${log_file}" >/dev/null
else
  curl -fsS -X POST "${MONITOR_URL%/}/api/ping/${JOB}/fail?token=${TOKEN}" --data-binary "@${log_file}" >/dev/null
  exit 1
fi
