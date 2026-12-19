#!/usr/bin/env bash
# SQLite -> Postgres copy for a self-hosted Workout Tracker.
# Edit the CONFIG block, then:
#   ./migrate.sh check
#   ./migrate.sh dry-run
#   ./migrate.sh run
#   ./migrate.sh pgloader     # fallback only
set -euo pipefail

##############################
# CONFIG — edit these
##############################
NETWORK="workout-tracker-pg_workout-tracker"
PGHOST="workout-tracker-db"
PGPORT="5432"
PGUSER="wt"                       # must be superuser (POSTGRES_USER in docker-compose.yml)
PGPASSWORD="your~actual~password"
PGDATABASE="wt"
PGSSLMODE="disable"

# Host path to the SQLite file (the app's database.db)
SQLITE_HOST_PATH="/path/to/your/database.db"

PYTHON_IMAGE="python:3.12-slim"
PGLOADER_IMAGE="dimitri/pgloader:latest"
##############################

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ACTION="${1:-}"

usage() {
  cat <<EOF
usage: $0 {check|dry-run|run|pgloader}

  check     connectivity, superuser, table list, type casts
  dry-run   coerce every row against Postgres types; no writes
  run       TRUNCATE + copy + reset sequences
  pgloader  fallback using migrate.load (usually worse)
EOF
  exit 2
}

[[ -n "$ACTION" ]] || usage

if [[ ! -f "$SQLITE_HOST_PATH" ]]; then
  echo "SQLite file not found: $SQLITE_HOST_PATH" >&2
  echo "Set SQLITE_HOST_PATH in $0" >&2
  exit 1
fi

if [[ "$PGPASSWORD" == "your~actual~password" ]]; then
  echo "Edit PGPASSWORD in $0 before running." >&2
  exit 1
fi

# Mount WAL/SHM next to the db so SQLite sees a consistent snapshot.
WAL_MOUNTS=(-v "$SQLITE_HOST_PATH":/data/database.db:ro)
[[ -f "${SQLITE_HOST_PATH}-wal" ]] && WAL_MOUNTS+=(-v "${SQLITE_HOST_PATH}-wal":/data/database.db-wal:ro)
[[ -f "${SQLITE_HOST_PATH}-shm" ]] && WAL_MOUNTS+=(-v "${SQLITE_HOST_PATH}-shm":/data/database.db-shm:ro)

urlencode() {
  # Minimal RFC 3986 encode for passwords in a URI.
  python3 - <<'PY' "$1"
import sys, urllib.parse
print(urllib.parse.quote(sys.argv[1], safe=""))
PY
}

run_python() {
  local mode="$1"
  docker run --rm \
    --network "$NETWORK" \
    "${WAL_MOUNTS[@]}" \
    -v "$HERE/migrate.py":/migrate.py:ro \
    -e SQLITE_PATH=/data/database.db \
    -e PGHOST="$PGHOST" \
    -e PGPORT="$PGPORT" \
    -e PGUSER="$PGUSER" \
    -e PGPASSWORD="$PGPASSWORD" \
    -e PGDATABASE="$PGDATABASE" \
    -e PGSSLMODE="$PGSSLMODE" \
    "$PYTHON_IMAGE" \
    bash -c "pip install -q psycopg2-binary && python /migrate.py ${mode}"
}

run_pgloader() {
  local enc
  enc="$(urlencode "$PGPASSWORD")"
  local uri="postgresql://${PGUSER}:${enc}@${PGHOST}:${PGPORT}/${PGDATABASE}"

  # Rewrite the INTO line so the password is not stored in migrate.load.
  local tmp
  tmp="$(mktemp)"
  sed -E "s#INTO postgresql://[^[:space:]]+#INTO ${uri}#" "$HERE/migrate.load" >"$tmp"

  echo "Starting pgloader (SBCL can sit silent for 30-90s; past ~2 min it is stuck)."
  docker run --rm \
    --network "$NETWORK" \
    "${WAL_MOUNTS[@]}" \
    -v "$tmp":/migrate.load:ro \
    -e PGPASSWORD="$PGPASSWORD" \
    "$PGLOADER_IMAGE" \
    pgloader --verbose --debug /migrate.load
  rm -f "$tmp"
}

case "$ACTION" in
  check|dry-run|run)
    [[ -f "$HERE/migrate.py" ]] || { echo "migrate.py missing next to $0" >&2; exit 1; }
    run_python "$ACTION"
    ;;
  pgloader)
    [[ -f "$HERE/migrate.load" ]] || { echo "migrate.load missing next to $0" >&2; exit 1; }
    run_pgloader
    ;;
  *)
    usage
    ;;
esac
