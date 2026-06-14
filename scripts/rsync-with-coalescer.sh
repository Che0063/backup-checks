#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 3 ]]; then
  echo "usage: $0 <job-slug> <source> <destination> [extra rsync args...]" >&2
  exit 2
fi

MONITOR_URL="${BACKUP_COALESCER_URL:?set BACKUP_COALESCER_URL, e.g. http://10.0.0.50:8080}"
TOKEN="${BACKUP_COALESCER_TOKEN:?set BACKUP_COALESCER_TOKEN}"
JOB="$1"
SOURCE="$2"
DESTINATION="$3"
shift 3

log_file="$(mktemp)"
cleanup() {
  rm -f "$log_file"
}
trap cleanup EXIT

ping() {
  local action="$1"
  curl -fsS -X POST "${MONITOR_URL%/}/api/ping/${JOB}/${action}?token=${TOKEN}" --data-binary "@${log_file}" >/dev/null || true
}

{
  echo "rsync job: ${JOB}"
  echo "source: ${SOURCE}"
  echo "destination: ${DESTINATION}"
  echo "started: $(date -Is)"
} >"$log_file"

curl -fsS "${MONITOR_URL%/}/api/ping/${JOB}/start?token=${TOKEN}" >/dev/null || true

if rsync -aHAX --numeric-ids --delete --info=stats2,progress2 "$@" "$SOURCE" "$DESTINATION" >>"$log_file" 2>&1; then
  {
    echo
    echo "finished: $(date -Is)"
    echo "status: success"
  } >>"$log_file"
  ping success
else
  exit_code=$?
  {
    echo
    echo "finished: $(date -Is)"
    echo "status: failure"
    echo "exit_code: ${exit_code}"
  } >>"$log_file"
  ping fail
  exit "$exit_code"
fi
