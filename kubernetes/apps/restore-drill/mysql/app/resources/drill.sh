#!/usr/bin/env bash
# Restore drill for the realm's MySQL dumps. Reads the restored backup volume in
# /restored, loads the newest dumps into a private MySQL in /scratch that has no
# network port, and checks their content against the oldest dumps still kept.
# Logs counts, never names. Exits non-zero at the first check that fails.
set -euo pipefail

SOCKET=/scratch/mysqld.sock

log() { echo "[restore-drill] $*"; }
fail() {
  echo "[restore-drill] FAIL: $*" >&2
  exit 1
}

sql() { mysql --no-defaults --socket="${SOCKET}" --user=root "$@"; }
count() { sql -N -B -e "$1"; }

dumps_of() { find /restored -maxdepth 1 -type f -name "$1-*.sql.gz" | sort; }

check_age() {
  local file="$1" max_hours="$2" stamp age
  stamp="$(basename "${file}" .sql.gz)"
  stamp="${stamp#*-}"
  age=$(($(date +%s) - $(date -d "${stamp:0:8} ${stamp:9:2}:${stamp:11:2}:${stamp:13:2}" +%s)))
  log "$(basename "${file}") is $((age / 3600))h old, limit ${max_hours}h"
  [ "${age}" -ge 0 ] || fail "$(basename "${file}") is dated in the future"
  [ "${age}" -le "$((max_hours * 3600))" ] || fail "$(basename "${file}") is too old"
}

load() {
  local file="$1" db="$2" name want got
  name="$(basename "${file}")"
  gunzip -t "${file}" || fail "${name} is not a complete gzip file"
  [[ "$(gunzip -c "${file}" | tail -n 1)" == "-- Dump completed"* ]] || fail "${name} was cut short"
  want="$(gunzip -c "${file}" | grep -c '^CREATE TABLE ' || true)"
  sql -e "CREATE DATABASE ${db} CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci"
  if ! gunzip -c "${file}" | sql "${db}" 2>/scratch/load.err; then
    fail "${name} did not load: $(grep -oE '^ERROR [0-9]+ \([0-9A-Z]+\) at line [0-9]+' /scratch/load.err || true)"
  fi
  got="$(count "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = '${db}' AND table_type = 'BASE TABLE'")"
  [ "${want}" -gt 0 ] && [ "${got}" -eq "${want}" ] || fail "${name} has ${want} tables but ${got} loaded"
  log "${name} loaded with ${got} tables"
}

at_least() {
  local what="$1" got="$2" min="$3"
  log "${what}: ${got}, at least ${min} expected"
  [ "${got}" -ge "${min}" ] || fail "${what} is ${got}, expected at least ${min}"
}

kept() {
  local what="$1" now="$2" before="$3"
  log "${what}: ${now} now, ${before} in the oldest dump"
  [ "$((now * 100))" -ge "$((before * MIN_KEPT_PERCENT))" ] || fail "${what} fell from ${before} to ${now}"
}

player_accounts() {
  count "SELECT COUNT(*) FROM $1.account WHERE username NOT LIKE 'RNDBOT%'"
}

player_characters() {
  count "SELECT COUNT(*) FROM $1.characters c JOIN $2.account a ON a.id = c.account WHERE a.username NOT LIKE 'RNDBOT%'"
}

last_save() { count "SELECT COALESCE(MAX(logout_time), 0) FROM $1.characters"; }

mapfile -t auth < <(dumps_of acore_auth)
mapfile -t characters < <(dumps_of acore_characters)
mapfile -t playerbots < <(dumps_of acore_playerbots)
mapfile -t world < <(dumps_of acore_world)
log "dumps found: auth ${#auth[@]}, characters ${#characters[@]}, playerbots ${#playerbots[@]}, world ${#world[@]}"
[ "${#auth[@]}" -gt 0 ] && [ "${#characters[@]}" -gt 0 ] && [ "${#playerbots[@]}" -gt 0 ] && [ "${#world[@]}" -gt 0 ] ||
  fail "at least one database has no dump in the restored volume"

check_age "${auth[-1]}" "${MAX_DUMP_AGE_HOURS}"
check_age "${characters[-1]}" "${MAX_DUMP_AGE_HOURS}"
check_age "${playerbots[-1]}" "${MAX_DUMP_AGE_HOURS}"
check_age "${world[-1]}" "${MAX_WORLD_AGE_HOURS}"

options=(
  --no-defaults
  --datadir=/scratch/data
  --disable-log-bin
  --innodb-buffer-pool-size=512M
  --innodb-doublewrite=OFF
  --innodb-flush-log-at-trx-commit=0
  --log-error=/scratch/mysqld.log
  --mysqlx=OFF
  --performance-schema=OFF
  --pid-file=/scratch/mysqld.pid
  --skip-networking
  --socket="${SOCKET}"
  --tmpdir=/scratch
)

log "starting a private MySQL"
mysqld "${options[@]}" --initialize-insecure ||
  fail "MySQL could not create an empty database: $(tail -n 5 /scratch/mysqld.log)"
mysqld "${options[@]}" &
for _ in $(seq 60); do
  sql -e "SELECT 1" >/dev/null 2>&1 && break
  sleep 1
done
sql -e "SELECT 1" >/dev/null 2>&1 || fail "MySQL did not start: $(tail -n 5 /scratch/mysqld.log)"

load "${auth[-1]}" auth
load "${characters[-1]}" characters
load "${playerbots[-1]}" playerbots
load "${world[-1]}" world
load "${auth[0]}" old_auth
load "${characters[0]}" old_characters

accounts="$(player_accounts auth)"
players="$(player_characters characters auth)"
items="$(count "SELECT COUNT(*) FROM characters.character_inventory i
  JOIN characters.item_instance t ON t.guid = i.item
  JOIN characters.characters c ON c.guid = i.guid
  JOIN auth.account a ON a.id = c.account
  WHERE a.username NOT LIKE 'RNDBOT%'")"
all_characters="$(count "SELECT COUNT(*) FROM characters.characters")"
bots="$(count "SELECT COUNT(*) FROM playerbots.playerbots_random_bots")"
creatures="$(count "SELECT COUNT(*) FROM world.creature_template")"
saved="$(last_save characters)"
old_accounts="$(player_accounts old_auth)"
old_players="$(player_characters old_characters old_auth)"
old_saved="$(last_save old_characters)"

at_least "player accounts" "${accounts}" 1
at_least "player characters" "${players}" 1
at_least "items those characters carry" "${items}" 1
log "characters, bots included: ${all_characters}"
at_least "random bot rows" "${bots}" 1
at_least "creature templates" "${creatures}" 10000
kept "player accounts" "${accounts}" "${old_accounts}"
kept "player characters" "${players}" "${old_players}"
log "newest character save: ${saved} now, ${old_saved} in the oldest dump"
[ "${saved}" -ge "${old_saved}" ] || fail "the newest dump holds an older realm than the oldest dump"

log "PASS"
