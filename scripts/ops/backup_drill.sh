#!/usr/bin/env bash
# Checks that dev/backup_loom.py produces a complete dump of the live ClickHouse
# database and, with --full-restore, that dev/restore_loom.py loads it back.
# With --postgres it also times a dump and restore of a copy of the cell's
# Postgres. Every stage is timed; the drill ends with one line per stage.
#
# 1. Print the target, check ClickHouse answers, snapshot the row count per table.
# 2. Run dev/backup_loom.py into a private temporary directory.
# 3. Check the manifest: complete, lists exactly the drill's tables, none
#    failed, each table has its file; report row-count drift against the
#    snapshot.
# 4. --full-restore: drop and recreate the scratch database <db>_drill, run
#    dev/restore_loom.py into it, and compare every table's row count with the
#    manifest. The scratch database is dropped on every exit path.
# 5. --postgres: in one repeatable-read snapshot of LOOM_PG_DRILL_DSN, count
#    every table of schema loom, pg_dump that snapshot, pg_restore it into the
#    scratch database <dbname>_drill on the same server with the cell's tenancy
#    marker, and compare every count. The scratch database is dropped on every
#    exit path.
#
# The ClickHouse stages read the live database and write only to <db>_drill.
# LOOM_PG_DRILL_DSN names a restored copy or point-in-time clone of the cell's
# Postgres that nothing serves from, never LOOM_PG_DSN: a dump of a serving
# primary holds locks and a snapshot that fail a rollout's migrations. The
# drill refuses it when its host, port and database are those of any host in
# LOOM_PG_DSN, when its role lacks the privileges of pg_read_all_stats (other
# roles' sessions would be hidden), or when another client is connected to it.
#
# The temporary directory (dumps, logs, the libpq service file) is removed on
# exit; a failing stage prints the tail of its log first. No password or DSN
# reaches an argument: ClickHouse's reaches curl on stdin, Postgres's a 0600
# service file (a DSN without a password leaves libpq to read PGPASSWORD).
#
# Usage:
#   ./scripts/ops/backup_drill.sh [--full-restore] [--postgres]
#
# Env: .env at the repository root (LOOM_CH_HOST, LOOM_CH_PORT, LOOM_CH_USER,
# LOOM_CH_PASSWORD, LOOM_CH_DATABASE; LOOM_CH_SECURE=true or port 8443 for
# HTTPS; LOOM_PG_DRILL_DSN for --postgres); PYTHON (default .venv/bin/python);
# PG_JOBS (parallel pg_dump and pg_restore jobs, default 4). Needs bash 5 or
# later (EPOCHREALTIME) and jq; --postgres needs psql, pg_dump and pg_restore on
# PATH, at least as new as the server.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO_ROOT"
PYTHON=${PYTHON:-.venv/bin/python}

log() { printf "\n\033[1;34m▸\033[0m %s\n" "$*"; }
ok() { printf "  \033[1;32m✓\033[0m %s\n" "$*"; }
fail() {
  printf "  \033[1;31m✗\033[0m %s\n" "$*" >&2
  exit 1
}
[[ -n ${EPOCHREALTIME:-} ]] || fail "bash 5 or later is required"

FULL_RESTORE=0
POSTGRES=0
for arg in "$@"; do
  case "$arg" in
    --full-restore) FULL_RESTORE=1 ;;
    --postgres) POSTGRES=1 ;;
    *) fail "unknown argument: $arg (usage: $0 [--full-restore] [--postgres])" ;;
  esac
done

[[ -f .env ]] || fail "no .env at $REPO_ROOT"
set -a
# shellcheck source=/dev/null
source .env
set +a
: "${LOOM_CH_HOST:?set LOOM_CH_HOST in .env}"
: "${LOOM_CH_PORT:?set LOOM_CH_PORT in .env}"
: "${LOOM_CH_USER:?set LOOM_CH_USER in .env}"
: "${LOOM_CH_DATABASE:?set LOOM_CH_DATABASE in .env}"
command -v jq >/dev/null || fail "jq is required"

PG_JOBS=${PG_JOBS:-4}
if [[ $POSTGRES -eq 1 ]]; then
  [[ -n "${LOOM_PG_DRILL_DSN:-}" ]] \
    || fail "--postgres needs LOOM_PG_DRILL_DSN: a restored copy or point-in-time clone of the cell's Postgres"
  for tool in psql pg_dump pg_restore; do
    command -v "$tool" >/dev/null || fail "$tool is required for --postgres"
  done
  [[ "$PG_JOBS" =~ ^[1-9][0-9]*$ ]] || fail "PG_JOBS must be a positive integer"
fi

DRILL_DB="${LOOM_CH_DATABASE}_drill"
if [[ $FULL_RESTORE -eq 1 && ("$DRILL_DB" == "$LOOM_CH_DATABASE" || "$DRILL_DB" == loom) ]]; then
  fail "the scratch database $DRILL_DB is a live database name; refusing"
fi

SCHEME=http
if [[ "$LOOM_CH_PORT" == "8443" || "${LOOM_CH_SECURE:-}" == "true" ]]; then SCHEME=https; fi
SCRATCH=$(mktemp -d "${TMPDIR:-/tmp}/loom-backup-drill.XXXXXX")
DRILL_CREATED=0
PG_DRILL_CREATED=0
SNAP_PID=""
SUMMARY=()

# Microseconds since the epoch, whatever the locale's decimal separator.
now_us() { echo "${EPOCHREALTIME/[^0-9]/}"; }
seconds() { awk -v us="$1" 'BEGIN { printf "%.1f", us / 1e6 }'; }
seconds_since() { seconds "$(($(now_us) - $1))"; }
dir_bytes() {
  "$PYTHON" -I -c 'import os, sys; print(sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(sys.argv[1]) for f in fs))' "$1"
}

# Writes the libpq service file from LOOM_PG_DRILL_DSN (read from the
# environment, never an argument): section [drill] for the copy, section
# [drill_restore] for the scratch database with the cell's tenancy marker,
# which goes in the file because its options override PGOPTIONS. Prints the
# host, port, database, user and scratch database, one a line; the scratch
# name is never empty, so $(...) strips no empty last line.
pg_service_file() {
  "$PYTHON" -I - "$1" <<'PY'
import os
import sys
from urllib.parse import unquote, urlsplit


def query_params(url):
    # libpq decodes only %XX in a URI, so '+' stays a plus (parse_qsl would not keep it).
    for pair in filter(None, url.query.split("&")):
        key, _, value = pair.partition("=")
        yield unquote(key), unquote(value)


def conninfo(name):
    url = urlsplit(os.environ[name])
    if url.scheme not in ("postgres", "postgresql"):
        sys.exit(f"{name} is not a postgres:// or postgresql:// URI")
    if "," in url.netloc.rpartition("@")[2]:
        sys.exit(f"{name} names more than one host")
    try:
        port = url.port
    except ValueError:
        sys.exit(f"{name} has an invalid port")
    info = {
        "host": unquote(url.hostname or ""),
        "port": str(port or ""),
        "user": unquote(url.username or ""),
        "password": unquote(url.password or ""),
        "dbname": unquote(url.path.lstrip("/")),
    }
    info.update(query_params(url))
    info = {k: v for k, v in info.items() if v}
    if "," in info.get("host", "") + info.get("port", ""):
        sys.exit(f"{name} names more than one host")
    if any("\n" in v or "\r" in v for v in [*info, *info.values()]):
        sys.exit(f"{name} holds a line break")
    return info


def address(info):
    return info.get("host", ""), info.get("port", "5432"), info.get("dbname", "")


def serving_addresses(dsn):
    """(host, port, database) of every host in the serving DSN, read loosely: the
    drill never connects to it, and a multi-host DSN or an odd port must not block it."""
    url = urlsplit(dsn)
    if url.scheme not in ("postgres", "postgresql"):
        sys.exit("LOOM_PG_DSN is not a postgres:// or postgresql:// URI; fix it or unset it for the drill")
    hosts, ports = [], []
    for part in url.netloc.rpartition("@")[2].split(","):
        host, port = part, ""
        if ":" in part and not part.endswith("]"):  # not [ipv6] without a port
            host, _, port = part.rpartition(":")
        hosts.append(unquote(host).strip("[]").lower())
        ports.append(port)
    db = unquote(url.path.lstrip("/"))
    for key, value in query_params(url):
        if key == "host":
            hosts = value.lower().split(",")
        elif key == "port":
            ports = value.split(",")
        elif key == "dbname":
            db = value
    if len(ports) == 1:  # one port serves every host
        ports *= len(hosts)
    for host, port in zip(hosts, ports):
        yield host, port or "5432", db


drill = conninfo("LOOM_PG_DRILL_DSN")
db = drill.get("dbname") or sys.exit("LOOM_PG_DRILL_DSN names no database")
serving = os.environ.get("LOOM_PG_DSN")
drill_host, port, dbname = address(drill)
# Host names compare without case; the printed target keeps the case as written.
if serving and (drill_host.lower(), port, dbname) in serving_addresses(serving):
    sys.exit("LOOM_PG_DRILL_DSN names the host, port and database of LOOM_PG_DSN, the serving cell")
scratch = f"{db}_drill"
# Postgres cuts a longer name to 63 bytes, which can make it the copy's own name.
if len(scratch.encode()) > 63:
    sys.exit(f"the scratch database name {scratch} is longer than 63 bytes; refusing")
restore = {**drill, "dbname": scratch}
restore["options"] = f"{drill.get('options', '')} -c loom.tenancy_checked=on".lstrip()
text = "".join(
    f"[{name}]\n" + "".join(f"{k}={v}\n" for k, v in section.items())
    for name, section in (("drill", drill), ("drill_restore", restore))
)
with os.fdopen(os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
    f.write(text)
print(*address(drill), drill.get("user", ""), scratch, sep="\n")
PY
}

# One statement through service $1 of the drill's service file; rows print
# tab-separated, notices (DROP ... IF EXISTS) are kept quiet.
pg_sql() {
  PGSERVICE=$1 psql -X -q -At -F $'\t' -v ON_ERROR_STOP=1 \
    -c "SET client_min_messages = warning" -c "$2"
}
pg_ident() { printf '"%s"' "${1//\"/\"\"}"; }

# The credentials reach curl on stdin as a config file, never in its argv
# (visible in ps) or in xtrace output.
ch_query() {
  { set +x; } 2>/dev/null
  local pw=${LOOM_CH_PASSWORD:-}
  pw=${pw//\\/\\\\}
  pw=${pw//\"/\\\"}
  printf 'user = "%s:%s"\n' "$LOOM_CH_USER" "$pw" \
    | curl -sfS -K - --data-binary "$1" "${SCHEME}://${LOOM_CH_HOST}:${LOOM_CH_PORT}/"
}

cleanup() {
  local rc=$?
  if [[ $DRILL_CREATED -eq 1 ]]; then
    if ch_query "DROP DATABASE IF EXISTS \`$DRILL_DB\` SYNC" >/dev/null; then
      echo "  scratch database $DRILL_DB dropped"
    else
      echo "  ! could not drop the scratch database $DRILL_DB; drop it by hand" >&2
    fi
  fi
  if [[ -n $SNAP_PID ]]; then kill "$SNAP_PID" 2>/dev/null || true; fi
  # FORCE ends pg_restore's workers still connected after an error, INT or TERM.
  if [[ $PG_DRILL_CREATED -eq 1 ]]; then
    local drop
    drop="DROP DATABASE IF EXISTS $(pg_ident "$PG_DRILL_DB") WITH (FORCE)"
    if pg_sql drill "$drop" >/dev/null; then
      echo "  scratch database $PG_DRILL_DB dropped"
    else
      echo "  ! could not drop the scratch database $PG_DRILL_DB; drop it by hand: $drop" >&2
    fi
  fi
  rm -rf "$SCRATCH"
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
# A write to the snapshot session after it ended exits through the cleanup.
trap 'exit 141' PIPE

# The last lines of a stage's log, then fail.
fail_with_log() {
  tail -n 20 "$2" >&2 || true
  fail "$1"
}

# Every refusal runs before the first dump, so a refused target is only read.
if [[ $POSTGRES -eq 1 ]]; then
  log "Postgres target"
  target=$(pg_service_file "$SCRATCH/pg_service.conf") || fail "the Postgres target is refused"
  {
    read -r PG_HOST
    read -r PG_PORT
    read -r PG_DB
    read -r PG_USER
    read -r PG_DRILL_DB
  } <<<"$target"
  export PGSERVICEFILE="$SCRATCH/pg_service.conf"
  echo "  ${PG_HOST:-local socket}:${PG_PORT} database ${PG_DB} user ${PG_USER:-default}"
  echo "  scratch database for the restore: $PG_DRILL_DB (dropped and recreated)"
  stats=$(pg_sql drill "SELECT pg_has_role(current_user, 'pg_read_all_stats', 'USAGE'), current_user") \
    || fail "Postgres at LOOM_PG_DRILL_DSN does not answer"
  # Without these privileges another role's sessions show no backend type, and
  # the check below would miss them.
  [[ ${stats%%$'\t'*} == t ]] \
    || fail "role ${stats#*$'\t'} cannot see other roles' sessions: GRANT pg_read_all_stats TO ${stats#*$'\t'} (or pg_monitor)"
  others=$(pg_sql drill "SELECT string_agg(format('pid %s (role %s, application %L)', pid, usename, application_name), ', ' ORDER BY pid) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() AND backend_type = 'client backend'") \
    || fail "could not read the sessions of $PG_DB"
  [[ -z "$others" ]] \
    || fail "another session is connected to $PG_DB: $others. Run the drill against a restored copy or point-in-time clone that nothing else is connected to"
  ok "nothing else is connected to $PG_DB"
fi

log "Target"
echo "  ${SCHEME}://${LOOM_CH_HOST}:${LOOM_CH_PORT} database ${LOOM_CH_DATABASE} user ${LOOM_CH_USER} password $([[ -n "${LOOM_CH_PASSWORD:-}" ]] && echo set || echo unset)"
version=$(ch_query "SELECT version()") || fail "ClickHouse does not answer"
echo "  server $version"

# The tables a backup must carry (TABLES_SQL in dev/backup_loom.py): every
# MergeTree-family table but the migration runner's; the manifest check below
# fails when the dump leaves one out.
mapfile -t TABLES < <(ch_query "SELECT name FROM system.tables WHERE database = '${LOOM_CH_DATABASE}' AND engine LIKE '%MergeTree' AND NOT startsWith(name, '_') AND NOT startsWith(name, '.') ORDER BY name")
[[ ${#TABLES[@]} -gt 0 ]] || fail "no tables in ${LOOM_CH_DATABASE}"
[[ $FULL_RESTORE -eq 1 ]] && echo "  scratch database for the restore: $DRILL_DB (dropped and recreated)"

log "Snapshotting row counts"
declare -A COUNTS
for t in "${TABLES[@]}"; do
  COUNTS[$t]=$(ch_query "SELECT count() FROM ${LOOM_CH_DATABASE}.${t}")
  printf "  %-28s %s\n" "$t" "${COUNTS[$t]}"
done

log "Running backup → $SCRATCH"
rc=0
start=$(now_us)
"$PYTHON" dev/backup_loom.py --out-dir "$SCRATCH" >"$SCRATCH/backup.log" 2>&1 || rc=$?
SUMMARY+=("clickhouse backup: $(seconds_since "$start") s")
case $rc in
  0) ok "backup completed" ;;
  1) fail_with_log "the backup is partial: a table failed (exit 1)" "$SCRATCH/backup.log" ;;
  2) fail_with_log "the backup refused to run: no target host or bad arguments (exit 2)" "$SCRATCH/backup.log" ;;
  *) fail_with_log "the backup failed (exit $rc)" "$SCRATCH/backup.log" ;;
esac

MANIFEST="$SCRATCH/manifest.json"
[[ -f "$MANIFEST" ]] || fail "manifest.json missing"
failed=$(jq -r '[.tables[] | select(has("error")) | .name] | join(" ")' "$MANIFEST")
[[ -z "$failed" ]] || fail "the backup recorded errors for: $failed"
[[ "$(jq -r '.complete' "$MANIFEST")" == "true" ]] || fail "the manifest is not marked complete"
listed=$(jq -r '[.tables[].name] | sort | join(" ")' "$MANIFEST")
expected=$(printf '%s\n' "${TABLES[@]}" | sort | paste -sd' ' -)
[[ "$listed" == "$expected" ]] || fail "manifest lists [$listed], the drill checks [$expected]"
ok "manifest complete, lists the ${#TABLES[@]} tables, none failed"

mismatch=0
for t in "${TABLES[@]}"; do
  f="$SCRATCH/${t}.jsonl"
  [[ -f "$f" ]] || fail "missing $f"
  lines=$(wc -l <"$f" | tr -d ' ')
  if [[ "$lines" != "${COUNTS[$t]}" ]]; then
    printf "  \033[1;33m!\033[0m %-28s file=%s expected=%s (rows written or replaced since the snapshot)\n" "$t" "$lines" "${COUNTS[$t]}"
    mismatch=$((mismatch + 1))
  fi
done
if [[ $mismatch -eq 0 ]]; then
  ok "all ${#TABLES[@]} table files match row counts"
else
  echo "  ($mismatch tables drifted between the snapshot and the dump; review manually)"
fi

if [[ $FULL_RESTORE -eq 1 ]]; then
  log "Full restore drill → $DRILL_DB"
  DRILL_CREATED=1
  ch_query "DROP DATABASE IF EXISTS \`$DRILL_DB\` SYNC" >/dev/null
  ch_query "CREATE DATABASE \`$DRILL_DB\`" >/dev/null
  ok "scratch database $DRILL_DB is empty"
  rc=0
  start=$(now_us)
  "$PYTHON" dev/restore_loom.py --in-dir "$SCRATCH" --database "$DRILL_DB" \
    >"$SCRATCH/restore.log" 2>&1 || rc=$?
  SUMMARY+=("clickhouse restore: $(seconds_since "$start") s")
  case $rc in
    0) ok "restore completed into $DRILL_DB" ;;
    1) fail_with_log "the restore is partial: a create or insert failed (exit 1)" "$SCRATCH/restore.log" ;;
    2) fail_with_log "the restore refused: live database, non-empty target tables, or a file that fails the manifest (exit 2)" "$SCRATCH/restore.log" ;;
    *) fail_with_log "the restore failed (exit $rc)" "$SCRATCH/restore.log" ;;
  esac
  bad=0
  # A table that collapses rows of one key (Replacing, Aggregating, Summing,
  # Collapsing) may merge in the scratch database right after its attach, so
  # fewer rows than dumped is expected there once a merge has run (an active
  # part spanning more than one block). Any other difference fails.
  while IFS=$'\t' read -r t want; do
    have=$(ch_query "SELECT count() FROM \`$DRILL_DB\`.\`$t\`")
    if [[ "$have" == "$want" ]]; then
      printf "  %-28s %s\n" "$t" "$have"
      continue
    fi
    merged=$(ch_query "SELECT countIf(min_block_number < max_block_number) > 0 AND any(t.engine) NOT IN ('MergeTree', 'ReplicatedMergeTree', 'SharedMergeTree') FROM system.parts AS p INNER JOIN system.tables AS t ON t.database = p.database AND t.name = p.table WHERE p.database = '$DRILL_DB' AND p.table = '$t' AND p.active")
    if [[ "$merged" == "1" && "$have" -lt "$want" ]]; then
      printf "  \033[1;33m!\033[0m %-26s restored=%s manifest=%s (collapsed by a merge after the attach)\n" "$t" "$have" "$want"
    else
      printf "  \033[1;31m✗\033[0m %-26s restored=%s manifest=%s\n" "$t" "$have" "$want" >&2
      bad=$((bad + 1))
    fi
  done < <(jq -r '.tables[] | select(has("rows")) | [.name, .rows] | @tsv' "$MANIFEST")
  [[ $bad -eq 0 ]] || fail "$bad tables restored a row count other than the manifest's"
  ok "every restored table matches the manifest"
fi

if [[ $POSTGRES -eq 1 ]]; then
  # The ClickHouse stages are done: free their dump before pg_dump writes beside it.
  for t in "${TABLES[@]}"; do rm -f "$SCRATCH/$t.jsonl"; done
  rm -f "$MANIFEST"
  log "Snapshotting Postgres row counts"
  # One repeatable-read transaction exports the snapshot pg_dump reads and
  # stays open until the dump ends, so every count is exactly what is dumped.
  start=$(now_us)
  coproc PGSNAP { PGSERVICE=drill exec psql -X -q -At -v ON_ERROR_STOP=1 2>"$SCRATCH/pg_snapshot.log"; }
  # Bash unsets PGSNAP once the process ends; the trap and the reads keep their own copies.
  SNAP_PID=$PGSNAP_PID SNAP_IN=${PGSNAP[1]} SNAP_OUT=${PGSNAP[0]}
  snap_sql() {
    printf '%s\n' "$1" >&"$SNAP_IN" || fail_with_log "the snapshot session ended" "$SCRATCH/pg_snapshot.log"
  }
  snap_read() {
    IFS= read -r "$1" <&"$SNAP_OUT" || fail_with_log "the snapshot session ended" "$SCRATCH/pg_snapshot.log"
  }
  snap_sql "BEGIN ISOLATION LEVEL REPEATABLE READ;"
  snap_sql "SELECT pg_export_snapshot();"
  snap_read SNAPSHOT
  snap_sql "SELECT table_name FROM information_schema.tables WHERE table_schema = 'loom' AND table_type = 'BASE TABLE' ORDER BY 1;"
  snap_sql '\echo __end__'
  PG_TABLES=()
  while snap_read line && [[ $line != __end__ ]]; do PG_TABLES+=("$line"); done
  [[ ${#PG_TABLES[@]} -gt 0 ]] || fail "no tables in schema loom of $PG_DB"
  declare -A PG_COUNTS
  for t in "${PG_TABLES[@]}"; do
    snap_sql "SELECT count(*) FROM loom.$(pg_ident "$t");"
    snap_read n
    PG_COUNTS[$t]=$n
    printf "  %-28s %s\n" "$t" "$n"
  done
  snap_sql "SELECT coalesce(sum(pg_total_relation_size(format('loom.%I', table_name)::regclass)), 0) FROM information_schema.tables WHERE table_schema = 'loom' AND table_type = 'BASE TABLE';"
  snap_read PG_BYTES
  SUMMARY+=("postgres counts: ${#PG_TABLES[@]} tables in $(seconds_since "$start") s")

  log "Running pg_dump of schema loom → $SCRATCH/pg"
  rc=0
  start=$(now_us)
  PGSERVICE=drill pg_dump --format=directory --jobs="$PG_JOBS" --schema=loom \
    --snapshot="$SNAPSHOT" --file="$SCRATCH/pg" >"$SCRATCH/pg_dump.log" 2>&1 || rc=$?
  [[ $rc -eq 0 ]] || fail_with_log "pg_dump failed (exit $rc)" "$SCRATCH/pg_dump.log"
  SUMMARY+=("postgres dump: $(dir_bytes "$SCRATCH/pg") bytes in $(seconds_since "$start") s")
  snap_sql "COMMIT;"
  exec {SNAP_IN}>&-
  wait "$SNAP_PID" || fail_with_log "the snapshot session failed" "$SCRATCH/pg_snapshot.log"
  SNAP_PID=""
  ok "pg_dump completed"

  log "Postgres restore → $PG_DRILL_DB"
  PG_DRILL_CREATED=1
  pg_sql drill "DROP DATABASE IF EXISTS $(pg_ident "$PG_DRILL_DB") WITH (FORCE)" >/dev/null
  pg_sql drill "CREATE DATABASE $(pg_ident "$PG_DRILL_DB")" >/dev/null 2>"$SCRATCH/pg_create.log" \
    || fail_with_log "could not create $PG_DRILL_DB: the drill's role needs CREATEDB on the copy" "$SCRATCH/pg_create.log"
  ok "scratch database $PG_DRILL_DB is empty"
  rc=0
  start=$(now_us)
  PGSERVICE=drill_restore pg_restore --jobs="$PG_JOBS" --exit-on-error --no-owner \
    --dbname="$PG_DRILL_DB" "$SCRATCH/pg" >"$SCRATCH/pg_restore.log" 2>&1 || rc=$?
  [[ $rc -eq 0 ]] || fail_with_log "pg_restore failed (exit $rc)" "$SCRATCH/pg_restore.log"
  us=$(($(now_us) - start))
  rate=$(awk -v b="$PG_BYTES" -v us="$us" 'BEGIN { printf "%.1f", b / us }')
  SUMMARY+=("postgres restore: $PG_BYTES bytes in $(seconds "$us") s ($rate MB/s)")
  ok "pg_restore completed into $PG_DRILL_DB"

  restored=$(pg_sql drill_restore "SELECT table_name FROM information_schema.tables WHERE table_schema = 'loom' AND table_type = 'BASE TABLE'") \
    || fail "could not list the tables of $PG_DRILL_DB"
  declare -A PG_RESTORED
  while IFS= read -r t; do [[ -n $t ]] && PG_RESTORED[$t]=1; done <<<"$restored"
  bad=0
  for t in "${PG_TABLES[@]}"; do
    have=missing
    if [[ -n ${PG_RESTORED[$t]:-} ]]; then
      have=$(pg_sql drill_restore "SELECT count(*) FROM loom.$(pg_ident "$t")")
    fi
    if [[ "$have" == "${PG_COUNTS[$t]}" ]]; then
      printf "  %-28s %s\n" "$t" "$have"
    else
      printf "  \033[1;31m✗\033[0m %-26s restored=%s snapshot=%s\n" "$t" "$have" "${PG_COUNTS[$t]}" >&2
      bad=$((bad + 1))
    fi
  done
  [[ $bad -eq 0 ]] || fail "$bad Postgres tables restored a row count other than the snapshot's"
  ok "every restored Postgres table matches the snapshot"
fi

log "Timings"
printf '  %s\n' "${SUMMARY[@]}"
echo
echo "Backup drill complete; the dump in $SCRATCH is removed on exit."
