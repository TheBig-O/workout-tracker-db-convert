## Workout Tracker: SQLite → PostgreSQL

Step-by-step migration for a self-hosted [Workout Tracker](https://github.com/jovandeginste/workout-tracker) Docker install. This is community tooling, not part of the upstream project.

The working path is:

1.  Stop the app so SQLite is idle, then back up `database.db`.
2.  Add Postgres on the same Compose network.
3.  Start the app **once** against the empty Postgres database so GORM AutoMigrate creates the tables, then stop it again.
4.  Copy **rows only** with `migrate.py` (via `migrate.sh`), using the Postgres column types.
5.  Start the app on Postgres. Keep the `/data` volume — GPX/FIT uploads stay there. Only `database.db` moves.

Do not skip step 3. A data-only copy into a database with no tables will fail. Letting `pgloader` invent tables from SQLite types will give you the wrong schema.

`pgloader` is included as a fallback. Use the Python path.

---

### What is in this repo

| File | Role |
| --- | --- |
| `docker-compose.yml` | Postgres target stack (app + Postgres 16) |
| `docker-compose.sqlite.yml` | Typical SQLite “before” stack (reference only) |
| `.env.example` | Copy to `.env`; set passwords and JWT key |
| `migrate.sh` | Wrapper you actually run |
| `migrate.py` | Copier that trusts the destination schema |
| `migrate.load` | `pgloader` fallback only |
| `README.md` | This guide |

---

### Prerequisites

*   Docker and Docker Compose on the host
*   Workout Tracker already running on **SQLite** (`WT_DSN=/data/database.db`)
*   A few minutes of downtime
*   The ability to keep `database.db` as a backup until you have used Postgres for several days

You do not need Postgres, Python, or `pgloader` installed on the host. The scripts run those tools in short-lived containers.

---

### Step 1 — Clone this repo

```sh
git clone https://github.com/<you>/<this-repo>.git
cd <this-repo>
chmod +x migrate.sh
cp .env.example .env
```

Edit `.env`:

```
POSTGRES_PASSWORD=a-new-long-random-string
WT_JWT_ENCRYPTION_KEY=the-same-key-you-already-use
```

Reuse your existing `WT_JWT_ENCRYPTION_KEY` so current sessions still make sense. Use a **new** strong `POSTGRES_PASSWORD`. Do not commit `.env`.

If you already have a Compose project for Workout Tracker, you can keep using that directory and copy only `migrate.sh`, `migrate.py`, and `migrate.load` into it. The steps below still apply; skip the files you do not need.

---

### Step 2 — Stop the app and back up SQLite

Stop the Workout Tracker **app** so nothing is writing to SQLite:

```sh
docker compose stop workout-tracker
```

If your current project uses a different Compose file:

```sh
docker compose -f docker-compose.sqlite.yml stop workout-tracker
# or whatever you already use
```

Checkpoint WAL, integrity-check, and keep a copy. If `database.db` is bind-mounted on the host:

```sh
sqlite3 /path/to/database.db "PRAGMA wal_checkpoint(TRUNCATE); PRAGMA integrity_check;"
cp -a /path/to/database.db /path/to/database.db.bak
```

If it lives in a named volume, copy it out first (`docker volume ls` for the exact name):

```sh
docker run --rm \
  -v workout-tracker_wt-data:/data \
  -v "$(pwd)":/backup \
  alpine cp -a /data/database.db /backup/database.db

sqlite3 ./database.db "PRAGMA wal_checkpoint(TRUNCATE); PRAGMA integrity_check;"
cp -a ./database.db ./database.db.bak
```

Leave the app **stopped**. You need the host path of `database.db` in step 7.

---

### Step 3 — Point Compose at Postgres (keep `/data`)

`docker-compose.yml` in this repo is the target stack:

*   Postgres 16 as `workout-tracker-db`
*   Workout Tracker with `WT_DATABASE_DRIVER=postgres`
*   Named network `workout-tracker-pg_workout-tracker` (this is the `NETWORK` value in `migrate.sh`)
*   Volume `wt-data` still mounted at `/data` for uploads

The important app environment:

```yaml
environment:
  WT_JWT_ENCRYPTION_KEY: ${WT_JWT_ENCRYPTION_KEY:?set WT_JWT_ENCRYPTION_KEY in .env}
  WT_DATABASE_DRIVER: postgres
  WT_DSN: "host=workout-tracker-db user=wt password=${POSTGRES_PASSWORD} dbname=wt port=5432 sslmode=disable TimeZone=UTC"
```

**Reuse your existing data volume** so GPX/FIT files stay put. If `docker volume ls` shows something like `workout-tracker_wt-data`, declare it as external in `docker-compose.yml` instead of creating a new empty volume:

```yaml
volumes:
  pgdata:
  wt-data:
    external: true
    name: workout-tracker_wt-data   # exact name from `docker volume ls`
```

If you already have a custom Compose file, you can add the `workout-tracker-db` service and switch `WT_DATABASE_DRIVER` / `WT_DSN` there instead of using this repo’s file. Both services must share a Docker network, and `migrate.sh` must use that network’s name.

---

### Step 4 — Start Postgres only

Bring the database up first. Do not start the app yet if you are grafting this onto an existing SQLite volume and want a clean AutoMigrate against empty Postgres.

```sh
docker compose up -d workout-tracker-db
docker compose exec workout-tracker-db psql -U wt -d wt -c 'SHOW is_superuser;'
# expect: on
```

Confirm the network name:

```sh
docker network ls | grep workout
# with this repo's compose:  workout-tracker-pg_workout-tracker
```

`POSTGRES_USER: wt` in the official Postgres image is a superuser. `migrate.sh` must connect as that user so it can `TRUNCATE`, disable triggers, and reset sequences. A separately `CREATE USER`’d `wt` usually is **not** a superuser.

---

### Step 5 — Let the app create the Postgres schema

Start Workout Tracker **once** against the empty Postgres database. Wait until the logs show it is serving and AutoMigrate has finished. Then **stop it again**. You want tables in place, and no writer, during the copy.

```sh
docker compose up -d workout-tracker
docker compose logs -f workout-tracker
# wait until it is listening on :8080, then Ctrl-C the logs
docker compose stop workout-tracker
```

Tables must exist:

```sh
docker compose exec workout-tracker-db psql -U wt -d wt -c '\dt'
```

If `\dt` is empty, the app never reached AutoMigrate. Fix `WT_DSN`, the network, or the password **before** copying data. Do not let `pgloader` create tables from SQLite.

---

### Step 6 — Configure `migrate.sh`

Edit the **CONFIG** block at the top of `migrate.sh`:

```sh
NETWORK="workout-tracker-pg_workout-tracker"
PGHOST="workout-tracker-db"
PGPORT="5432"
PGUSER="wt"                       # must be superuser; see SHOW is_superuser
PGPASSWORD="the-same-password-as-POSTGRES_PASSWORD"
PGDATABASE="wt"
PGSSLMODE="disable"

SQLITE_HOST_PATH="/path/to/your/database.db"   # host path, not /data/database.db
```

`SQLITE_HOST_PATH` is the path on the **host** (bind mount, or the copy you made in step 2). `migrate.sh` mounts `-wal` / `-shm` next to it if those files exist.

---

### Step 7 — Check, dry-run, then copy

```sh
./migrate.sh check      # connectivity, superuser, table list, type casts
./migrate.sh dry-run    # coerce every row against Postgres types; no writes
./migrate.sh run        # TRUNCATE + INSERT + reset sequences
```

`check` must show `superuser = on` and matching table names on both sides. `dry-run` reports coercion issues without writing. `run` truncates Postgres tables, copies rows, and resets SERIAL / identity sequences.

The Python copier:

*   Reads SQLite, writes Postgres using **destination** column types
*   Turns `0` / `1` into booleans only on actual `boolean` columns
*   Handles `jsonb`, `timestamptz`, and `bytea` (GPX/FIT blobs)
*   Disables triggers during the copy
*   Prints a row-count reconciliation when it finishes

---

### Step 8 — Start the app on Postgres and verify

```sh
docker compose up -d workout-tracker
docker compose logs -f workout-tracker
```

Spot-check:

*   You can log in
*   Existing workouts, routes, and equipment are present
*   A GPX/FIT file that was already on disk still opens (those files never left `/data`)
*   Creating a new workout succeeds

Keep `database.db.bak` (and the original volume) until you have used Postgres for a few days.

---

### If you already have a custom Compose file

You do not have to switch to this repo’s `docker-compose.yml`. Minimum requirements:

1.  A Postgres service on the same Docker network as the app.
2.  Database `wt` (or whatever you set in `PGDATABASE`) already created.
3.  `WT_DATABASE_DRIVER=postgres` and a working `WT_DSN`.
4.  App started once against Postgres so tables exist, then stopped.
5.  `migrate.sh` `NETWORK` / `PGHOST` / `PGUSER` / `PGPASSWORD` matching that stack.
6.  `PGUSER` is a superuser (`SHOW is_superuser;` → `on`).

---

### Why `pgloader` hung or wrecked data

These are independent. Hitting any one of them looks like a hang or a half-migrated database.

| Problem | What happens |
| --- | --- |
| `CAST type numeric to boolean` | **Every** SQLite number becomes `true`/`false`: IDs, durations, weights, lat/lon |
| Password only in `PGPASSWORD`, not in the URI | `dimitri/pgloader` often ignores the env var; auth retries until it looks wedged |
| `SET session_replication_role = replica` as a non-superuser | Needs a superuser |
| `WITH data only` into a database with no tables | Workout Tracker must create the schema first |
| App still running, or `-wal`/`-shm` not mounted | SQLite lock, or a stale snapshot |
| `workers = 2` against SQLite | SQLite + WAL does not like concurrent readers |

The `dimitri/pgloader` image is silent for 30–90 seconds while SBCL starts. That is normal. Past ~2 minutes with `--verbose --debug` it is stuck — Ctrl-C and use `./migrate.sh run`.

---

### `pgloader` fallback

`migrate.load` has the global numeric→boolean CAST removed, forces `workers = 1`, and uses `tinyint-to-boolean` only. `./migrate.sh pgloader` injects the (URL-encoded) password into the URI and mounts `-wal`/`-shm` if present.

```sh
./migrate.sh pgloader
```

Do not add a global `numeric to boolean` CAST. If `check` reports a specific column that must be boolean, add a **per-column** CAST for that column only.

---

### Troubleshooting

**`SQLite file not found`**  
`SQLITE_HOST_PATH` in `migrate.sh` is wrong. Use the host path, or the copy from step 2.

**`Edit PGPASSWORD in migrate.sh before running`**  
The placeholder is still there. It must match `POSTGRES_PASSWORD` in `.env`.

**`superuser = off`**  
Connect as `POSTGRES_USER` from the official image, or temporarily `ALTER USER wt WITH SUPERUSER` for the copy only.

**`check` lists SQLite tables that Postgres does not have**  
AutoMigrate never ran. Repeat step 5 and confirm `\dt`.

**`dry-run` fails on a column**  
Read the type it printed. Booleans should only be coerced on boolean columns. Timestamps that are already ISO text usually pass through.

**App starts but looks empty**  
You copied into a different database or the app is still on SQLite. Confirm `WT_DATABASE_DRIVER=postgres` and that `WT_DSN` points at `workout-tracker-db`.

**Uploads missing after the switch**  
`/data` is a new empty volume. Point `wt-data` at the original volume (step 3).

---

### Safety

*   This copies data. It does not delete your SQLite file.
*   `./migrate.sh run` **truncates** the Postgres tables it copies into. That is why you AutoMigrate first (empty tables) and only then copy.
*   Do not point `SQLITE_HOST_PATH` at the only copy of `database.db` without a `.bak`.
*   Do not run this against a production Postgres instance that already has data you care about.

---

### License

Scripts in this repo are provided as-is for operators migrating their own install. Workout Tracker itself remains under its upstream license.
