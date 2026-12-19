#!/usr/bin/env python3
"""Copy data from SQLite into an existing PostgreSQL schema.

Destination column types win. SQLite integers become booleans only when the
Postgres column is actually boolean. Intended for Workout Tracker (and similar
GORM apps) after the app has already created the Postgres tables.

Usage:
  python migrate.py check
  python migrate.py dry-run
  python migrate.py run

Env:
  SQLITE_PATH   path to database.db inside the container (default /data/database.db)
  PGHOST PGPORT PGUSER PGPASSWORD PGDATABASE PGSSLMODE
"""

from __future__ import annotations

import datetime as dt
import decimal
import json
import os
import sqlite3
import sys
import uuid
from collections import defaultdict
from typing import Any

try:
    import psycopg2
    import psycopg2.extras
    from psycopg2 import sql
except ImportError:
    sys.stderr.write("psycopg2 is required. pip install psycopg2-binary\n")
    sys.exit(2)


SQLITE_INTERNAL = frozenset(
    {
        "sqlite_sequence",
        "sqlite_stat1",
        "sqlite_stat2",
        "sqlite_stat3",
        "sqlite_stat4",
        "sqlite_master",
    }
)

TRUE_VALUES = frozenset({"1", "t", "true", "y", "yes", "on"})
FALSE_VALUES = frozenset({"0", "f", "false", "n", "no", "off"})


def env(name: str, default: str | None = None) -> str:
    val = os.environ.get(name, default)
    if val is None or val == "":
        sys.stderr.write(f"missing required env: {name}\n")
        sys.exit(2)
    return val


def sqlite_connect(path: str) -> sqlite3.Connection:
    if not os.path.isfile(path):
        sys.stderr.write(f"SQLite file not found: {path}\n")
        sys.exit(2)
    uri = f"file:{path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA foreign_keys = OFF")
    return conn


def pg_connect() -> Any:
    return psycopg2.connect(
        host=env("PGHOST"),
        port=os.environ.get("PGPORT", "5432"),
        user=env("PGUSER"),
        password=os.environ.get("PGPASSWORD", ""),
        dbname=env("PGDATABASE"),
        sslmode=os.environ.get("PGSSLMODE", "disable"),
    )


def sqlite_tables(sconn: sqlite3.Connection) -> list[str]:
    rows = sconn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [r[0] for r in rows if r[0] not in SQLITE_INTERNAL]


def sqlite_columns(sconn: sqlite3.Connection, table: str) -> list[tuple[str, str]]:
    rows = sconn.execute(f'PRAGMA table_info("{table}")').fetchall()
    # cid, name, type, notnull, dflt_value, pk
    return [(r[1], (r[2] or "").upper()) for r in rows]


def sqlite_count(sconn: sqlite3.Connection, table: str) -> int:
    return int(sconn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])


def pg_tables(pconn) -> set[str]:
    with pconn.cursor() as cur:
        cur.execute(
            """
            SELECT tablename
            FROM pg_catalog.pg_tables
            WHERE schemaname = 'public'
            """
        )
        return {r[0] for r in cur.fetchall()}


def pg_columns(pconn, table: str) -> list[tuple[str, str, str]]:
    """Return (column_name, data_type, udt_name) in ordinal order."""
    with pconn.cursor() as cur:
        cur.execute(
            """
            SELECT column_name, data_type, udt_name
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = %s
            ORDER BY ordinal_position
            """,
            (table,),
        )
        return [(r[0], r[1], r[2]) for r in cur.fetchall()]


def pg_count(pconn, table: str) -> int:
    with pconn.cursor() as cur:
        cur.execute(sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(table)))
        return int(cur.fetchone()[0])


def pg_is_superuser(pconn) -> bool:
    with pconn.cursor() as cur:
        cur.execute("SELECT current_setting('is_superuser')")
        return cur.fetchone()[0] == "on"


def pg_current_user(pconn) -> str:
    with pconn.cursor() as cur:
        cur.execute("SELECT current_user")
        return cur.fetchone()[0]


def fk_graph(pconn, tables: list[str]) -> dict[str, set[str]]:
    """table -> set of tables it REFERENCES (parents)."""
    deps: dict[str, set[str]] = defaultdict(set)
    with pconn.cursor() as cur:
        cur.execute(
            """
            SELECT
                tc.table_name AS child,
                ccu.table_name AS parent
            FROM information_schema.table_constraints AS tc
            JOIN information_schema.constraint_column_usage AS ccu
              ON ccu.constraint_name = tc.constraint_name
             AND ccu.table_schema = tc.table_schema
            WHERE tc.constraint_type = 'FOREIGN KEY'
              AND tc.table_schema = 'public'
            """
        )
        for child, parent in cur.fetchall():
            if child in tables and parent in tables and child != parent:
                deps[child].add(parent)
    for t in tables:
        deps.setdefault(t, set())
    return deps


def topo_order(tables: list[str], deps: dict[str, set[str]]) -> list[str]:
    remaining = set(tables)
    ordered: list[str] = []
    while remaining:
        ready = [t for t in remaining if deps[t].isdisjoint(remaining)]
        if not ready:
            # Cycle: append the rest in original order.
            ordered.extend(sorted(remaining))
            break
        ready.sort()
        ordered.extend(ready)
        remaining.difference_update(ready)
    return ordered


def parse_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, decimal.Decimal)):
        return bool(value) and value != 0
    s = str(value).strip().lower()
    if s == "":
        return None
    if s in TRUE_VALUES:
        return True
    if s in FALSE_VALUES:
        return False
    raise ValueError(f"cannot coerce {value!r} to boolean")


def parse_timestamp(value: Any) -> Any:
    if value is None or value == "":
        return None
    if isinstance(value, (dt.datetime, dt.date)):
        return value
    if isinstance(value, (int, float)):
        # Unix seconds vs milliseconds.
        n = float(value)
        if n > 1e12:
            n /= 1000.0
        return dt.datetime.fromtimestamp(n, tz=dt.timezone.utc)
    s = str(value).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return dt.datetime.fromisoformat(s)
    except ValueError:
        pass
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d",
        "%Y/%m/%d %H:%M:%S",
    ):
        try:
            return dt.datetime.strptime(s, fmt)
        except ValueError:
            continue
    return s  # let Postgres try


def parse_json(value: Any) -> Any:
    if value is None or value == "":
        return None
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    s = str(value)
    json.loads(s)  # validate
    return s


def parse_bytea(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, memoryview):
        return bytes(value)
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    return str(value).encode("utf-8")


def parse_uuid(value: Any) -> Any:
    if value is None or value == "":
        return None
    return str(uuid.UUID(str(value)))


def parse_int(value: Any) -> Any:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return int(value)
    return int(value)


def parse_float(value: Any) -> Any:
    if value is None or value == "":
        return None
    return float(value)


def parse_numeric(value: Any) -> Any:
    if value is None or value == "":
        return None
    return decimal.Decimal(str(value))


def coerce(value: Any, data_type: str, udt_name: str) -> Any:
    dt_l = (data_type or "").lower()
    udt = (udt_name or "").lower()

    if value is None:
        return None

    if dt_l == "boolean" or udt == "bool":
        return parse_bool(value)
    if dt_l in {"json", "jsonb"} or udt in {"json", "jsonb"}:
        return parse_json(value)
    if dt_l == "bytea" or udt == "bytea":
        return parse_bytea(value)
    if "timestamp" in dt_l or udt in {"timestamp", "timestamptz"}:
        return parse_timestamp(value)
    if dt_l == "date" or udt == "date":
        ts = parse_timestamp(value)
        if isinstance(ts, dt.datetime):
            return ts.date()
        return ts
    if dt_l == "uuid" or udt == "uuid":
        return parse_uuid(value)
    if dt_l in {"integer", "bigint", "smallint"} or udt in {"int2", "int4", "int8"}:
        return parse_int(value)
    if dt_l in {"real", "double precision"} or udt in {"float4", "float8"}:
        return parse_float(value)
    if dt_l in {"numeric", "decimal"} or udt == "numeric":
        return parse_numeric(value)
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return value
    return value


def mapping_notes(
    s_cols: list[tuple[str, str]], p_cols: list[tuple[str, str, str]]
) -> list[str]:
    p_by_name = {c[0]: c for c in p_cols}
    notes = []
    for name, stype in s_cols:
        if name not in p_by_name:
            notes.append(f"  SKIP sqlite column {name!r} ({stype}) — not in Postgres")
            continue
        _, data_type, udt = p_by_name[name]
        dest = f"{data_type}/{udt}"
        if data_type == "boolean" or udt == "bool":
            notes.append(f"  CAST {name}: sqlite {stype or 'NUMERIC'} -> boolean")
        elif "timestamp" in data_type:
            notes.append(f"  CAST {name}: sqlite {stype or 'TEXT'} -> {dest}")
        elif data_type in {"json", "jsonb"}:
            notes.append(f"  CAST {name}: sqlite {stype or 'TEXT'} -> {dest}")
        elif data_type == "bytea":
            notes.append(f"  CAST {name}: sqlite {stype or 'BLOB'} -> bytea")
    for name, data_type, udt in p_cols:
        if name not in {c[0] for c in s_cols}:
            notes.append(f"  Postgres-only column {name!r} ({data_type}) — inserted as DEFAULT/NULL")
    return notes


def copy_table(
    sconn: sqlite3.Connection,
    pconn,
    table: str,
    s_cols: list[tuple[str, str]],
    p_cols: list[tuple[str, str, str]],
    dry_run: bool,
    batch_size: int = 500,
) -> tuple[int, int]:
    s_names = [c[0] for c in s_cols]
    p_names = [c[0] for c in p_cols]
    common = [n for n in p_names if n in s_names]
    if not common:
        print(f"  ! {table}: no overlapping columns, skipped")
        return 0, 0

    p_meta = {c[0]: (c[1], c[2]) for c in p_cols}
    quoted_src = ", ".join(f'"{n}"' for n in common)
    src_rows = sconn.execute(f'SELECT {quoted_src} FROM "{table}"').fetchall()

    coerced: list[tuple[Any, ...]] = []
    errors = 0
    for i, row in enumerate(src_rows, start=1):
        values = []
        try:
            for name in common:
                raw = row[name]
                dtype, udt = p_meta[name]
                values.append(coerce(raw, dtype, udt))
            coerced.append(tuple(values))
        except Exception as exc:  # noqa: BLE001
            errors += 1
            print(f"  ! {table} row {i}: {exc}")
            if errors >= 20:
                print(f"  ! {table}: too many coerce errors, stopping this table")
                break

    if dry_run:
        print(f"  ~ {table}: would insert {len(coerced)} rows ({errors} coerce errors)")
        return len(coerced), errors

    insert = sql.SQL("INSERT INTO {} ({}) VALUES %s").format(
        sql.Identifier(table),
        sql.SQL(", ").join(sql.Identifier(n) for n in common),
    )
    with pconn.cursor() as cur:
        for start in range(0, len(coerced), batch_size):
            chunk = coerced[start : start + batch_size]
            psycopg2.extras.execute_values(cur, insert.as_string(pconn), chunk, page_size=batch_size)
    print(f"  + {table}: inserted {len(coerced)} rows ({errors} coerce errors)")
    return len(coerced), errors


def reset_sequences(pconn, tables: list[str]) -> None:
    table_set = set(tables)
    with pconn.cursor() as cur:
        cur.execute(
            """
            SELECT
                c.relname AS table_name,
                a.attname AS column_name,
                pg_get_serial_sequence(n.nspname || '.' || c.relname, a.attname) AS seq
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_attribute a ON a.attrelid = c.oid
            WHERE n.nspname = 'public'
              AND c.relkind = 'r'
              AND a.attnum > 0
              AND NOT a.attisdropped
              AND pg_get_serial_sequence(n.nspname || '.' || c.relname, a.attname) IS NOT NULL
            """
        )
        for table, column, seq in cur.fetchall():
            if table not in table_set or not seq:
                continue
            stmt = sql.SQL(
                "SELECT setval(%s, COALESCE((SELECT MAX({col}) FROM {tbl}), 1), true)"
            ).format(col=sql.Identifier(column), tbl=sql.Identifier(table))
            cur.execute(stmt, (seq,))
            val = cur.fetchone()[0]
            print(f"  sequence {table}.{column} -> {val}")


def truncate_all(pconn, tables: list[str]) -> None:
    if not tables:
        return
    stmt = sql.SQL("TRUNCATE {} RESTART IDENTITY CASCADE").format(
        sql.SQL(", ").join(sql.Identifier(t) for t in tables)
    )
    with pconn.cursor() as cur:
        cur.execute(stmt)


def cmd_check(sconn, pconn, tables: list[str]) -> int:
    user = pg_current_user(pconn)
    superuser = pg_is_superuser(pconn)
    print(f"Postgres user : {user}")
    print(f"superuser     : {'on' if superuser else 'off'}")
    if not superuser:
        print("WARNING: not superuser. Trigger disable / replica role will fail.")
        print("         Use PGUSER=postgres, or: ALTER USER wt WITH SUPERUSER;")
    print()
    print(f"{'table':<32} {'sqlite':>10} {'postgres':>10}  notes")
    print("-" * 78)
    missing_pg = []
    for table in tables:
        sc = sqlite_count(sconn, table)
        if table not in pg_tables(pconn):
            print(f"{table:<32} {sc:>10} {'MISSING':>10}  create schema via the app first")
            missing_pg.append(table)
            continue
        pc = pg_count(pconn, table)
        s_cols = sqlite_columns(sconn, table)
        p_cols = pg_columns(pconn, table)
        notes = mapping_notes(s_cols, p_cols)
        flag = ""
        if pc and sc:
            flag = "  postgres already has rows"
        print(f"{table:<32} {sc:>10} {pc:>10}{flag}")
        for n in notes:
            print(n)
    extra = sorted(pg_tables(pconn) - set(tables) - {"schema_migrations", "goose_db_version"})
    if extra:
        print()
        print("Postgres-only tables (not copied):", ", ".join(extra))
    if missing_pg:
        print()
        print("ERROR: Postgres is missing tables. Start Workout Tracker against Postgres")
        print("once so GORM AutoMigrate can create the schema, then stop it and re-run.")
        return 1
    if not superuser:
        return 1
    print()
    print("check OK")
    return 0


def cmd_copy(sconn, pconn, tables: list[str], dry_run: bool) -> int:
    present = [t for t in tables if t in pg_tables(pconn)]
    missing = [t for t in tables if t not in pg_tables(pconn)]
    if missing:
        print("ERROR: missing Postgres tables:", ", ".join(missing))
        print("Start the app against Postgres once to create the schema, then retry.")
        return 1

    deps = fk_graph(pconn, present)
    order = topo_order(present, deps)
    print("copy order (parents first):", ", ".join(order))

    superuser = pg_is_superuser(pconn)
    replica = False

    if dry_run:
        print("DRY RUN — no writes")
        total_err = 0
        for table in order:
            s_cols = sqlite_columns(sconn, table)
            p_cols = pg_columns(pconn, table)
            _, err = copy_table(sconn, pconn, table, s_cols, p_cols, dry_run=True)
            total_err += err
        print(f"dry-run done, coerce errors={total_err}")
        return 1 if total_err else 0

    if superuser:
        with pconn.cursor() as cur:
            cur.execute("SET session_replication_role = replica")
        replica = True
        print("session_replication_role = replica")
    else:
        print("WARNING: not superuser; inserting in FK order and hoping constraints allow it")

    print("TRUNCATE ... RESTART IDENTITY CASCADE")
    truncate_all(pconn, order)

    total_err = 0
    copied = {}
    for table in order:
        s_cols = sqlite_columns(sconn, table)
        p_cols = pg_columns(pconn, table)
        n, err = copy_table(sconn, pconn, table, s_cols, p_cols, dry_run=False)
        copied[table] = n
        total_err += err

    print("resetting sequences")
    reset_sequences(pconn, order)

    if replica:
        with pconn.cursor() as cur:
            cur.execute("SET session_replication_role = origin")

    pconn.commit()

    print()
    print(f"{'table':<32} {'sqlite':>10} {'copied':>10} {'postgres':>10}")
    print("-" * 66)
    mismatch = False
    for table in order:
        sc = sqlite_count(sconn, table)
        pc = pg_count(pconn, table)
        print(f"{table:<32} {sc:>10} {copied.get(table, 0):>10} {pc:>10}")
        if sc != pc:
            mismatch = True
    if total_err or mismatch:
        print()
        print("WARNING: row counts differ or coerce errors occurred. Inspect before going live.")
        return 1
    print()
    print("migration OK")
    return 0


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in {"check", "dry-run", "run"}:
        sys.stderr.write("usage: migrate.py {check|dry-run|run}\n")
        return 2

    sqlite_path = os.environ.get("SQLITE_PATH", "/data/database.db")
    mode = sys.argv[1]
    print(f"SQLite : {sqlite_path}")
    print(f"Postgres: {os.environ.get('PGUSER')}@{os.environ.get('PGHOST')}:{os.environ.get('PGPORT', '5432')}/{os.environ.get('PGDATABASE')}")
    print()

    sconn = sqlite_connect(sqlite_path)
    pconn = pg_connect()
    pconn.autocommit = False
    try:
        tables = sqlite_tables(sconn)
        if not tables:
            print("SQLite has no user tables")
            return 1
        if mode == "check":
            pconn.autocommit = True
            rc = cmd_check(sconn, pconn, tables)
        else:
            rc = cmd_copy(sconn, pconn, tables, dry_run=(mode == "dry-run"))
            if rc != 0 and mode == "run":
                pconn.rollback()
        return rc
    finally:
        sconn.close()
        pconn.close()


if __name__ == "__main__":
    sys.exit(main())
