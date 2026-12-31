#!/usr/bin/env bash
# Starts Silo on the restored database copy in this pod and checks that it gets
# ready, stays up for HOLD_SECONDS and keeps its rows. Writes {"state","summary"}
# to the termination log: success, failure (this Silo version is at fault) or
# error (the copy is unusable, so nothing was tested). Logs counts, never names.
set -uo pipefail

TABLES=(api_keys library_collections media_items plugin_installations user_profiles user_watch_history user_watch_progress users)
READY="http://127.0.0.1:${PORT}/api/v1/ready"

verdict() {
  local state="$1" summary="$2"
  if [ "${state}" = failure ] && ! sql "SELECT 1" >/dev/null; then
    state=error
    summary="the database copy stopped answering"
  fi
  printf '{"state":"%s","summary":"%s"}' "${state}" "${summary}" >"${VERDICT_FILE:-/dev/termination-log}"
  echo "[update-test] ${state}: ${summary}"
  [ "${state}" = success ] && exit 0
  exit 1
}

sql() { psql "${DATABASE_URL}" -XAtq -v ON_ERROR_STOP=1 -c "$1" 2>/dev/null; }
rows() { sql "SELECT count(*) FROM public.$1"; }
migrations() { sql "SELECT count(DISTINCT version_id) FROM public.goose_db_version WHERE is_applied"; }
is_ready() { [[ "$(curl -fsS -m 5 "${READY}" 2>/dev/null)" == *'"status":"ok"'* ]]; }
is_running() { kill -0 "${pid}" 2>/dev/null; }

age="$(sql "SELECT floor(extract(epoch FROM now() - pg_last_xact_replay_timestamp()) / 3600)")"
[ -n "${age}" ] || verdict error "the restored copy does not say how old it is"
[ "${age}" -le "${MAX_AGE_HOURS}" ] || verdict error "the newest backup is ${age} hours old"

declare -A before
for table in "${TABLES[@]}"; do
  before[${table}]="$(rows "${table}")"
  echo "[update-test] before: ${table} ${before[${table}]:-missing}"
done
[ "${before[users]:-0}" -gt 0 ] && [ "${before[media_items]:-0}" -gt 0 ] ||
  verdict error "the restored copy has no users or no titles"
applied="$(migrations)"

silo &
pid=$!
SECONDS=0
until is_ready; do
  is_running || verdict failure "stopped by itself after ${SECONDS}s, before it was ready"
  [ "${SECONDS}" -lt "${START_SECONDS}" ] || verdict failure "not ready after ${START_SECONDS}s"
  sleep 1
done
took="${SECONDS}"

curl -fsS -m 5 -o /dev/null "http://127.0.0.1:${PORT}/" || verdict failure "ready after ${took}s, but the web page does not load"
while [ "${SECONDS}" -lt "$((took + HOLD_SECONDS))" ]; do
  is_running || verdict failure "stopped by itself ${SECONDS}s after its start"
  sleep 1
done
is_ready || verdict failure "ready after ${took}s, but no longer ${HOLD_SECONDS}s later"

lost=()
for table in "${TABLES[@]}"; do
  now="$(rows "${table}")"
  echo "[update-test] after: ${table} ${now:-missing}"
  [ "${now:-0}" -ge "${before[${table}]:-0}" ] || lost+=("${table}")
done
[ "${#lost[@]}" -eq 0 ] || verdict failure "ready after ${took}s, but fewer rows in: ${lost[*]}"

changes="$(($(migrations || echo "${applied:-0}") - ${applied:-0}))"
verdict success "ready in ${took}s, database changes: ${changes}, no rows lost"
