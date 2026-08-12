"""Apply numbered SQL migrations, exactly once each.

Postgres runs /docker-entrypoint-initdb.d only on a brand new data directory, so
it cannot evolve a database that already holds data. This runner replaces it:
migrations live in db/migrations/NNN_name.sql, and a schema_migrations table
records which have been applied. A fresh database runs all of them and lands
exactly where production is; an existing one runs only what is new.
"""

import argparse
import hashlib
import logging
import os
from pathlib import Path

import psycopg

from ogn_utilities.db import connect
from ogn_utilities.log import configure as configure_logging

log = logging.getLogger(__name__)

# Guards against two containers racing to migrate on simultaneous startup. The
# number is arbitrary but must stay stable - it only has to be unique within
# this database.
ADVISORY_LOCK_ID = 4711_0001

BOOTSTRAP_SQL = """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version     text PRIMARY KEY,
        checksum    text NOT NULL,
        applied_at  timestamptz NOT NULL DEFAULT now()
    )
"""


def migrations_dir() -> Path:
    """db/migrations, from $OGN_MIGRATIONS_DIR or relative to the project root."""
    if env := os.environ.get("OGN_MIGRATIONS_DIR"):
        return Path(env)
    # src/ogn_utilities/migrate.py -> project root
    return Path(__file__).resolve().parents[2] / "db" / "migrations"


def discover(directory: Path) -> list[tuple[str, str]]:
    """Every .sql file in the directory as (version, sql), ordered by filename."""
    if not directory.is_dir():
        raise FileNotFoundError(f"migrations directory not found: {directory}")
    return [(p.stem, p.read_text(encoding="utf-8")) for p in sorted(directory.glob("*.sql"))]


def checksum(sql: str) -> str:
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()[:16]


def applied_versions(conn: psycopg.Connection) -> dict[str, str]:
    rows = conn.execute("SELECT version, checksum FROM schema_migrations").fetchall()
    return {version: digest for version, digest in rows}


def run(conn: psycopg.Connection, baseline: bool = False) -> int:
    """Apply every pending migration. Returns how many were applied."""
    conn.execute(BOOTSTRAP_SQL)
    conn.commit()

    already = applied_versions(conn)
    pending = []

    for version, sql in discover(migrations_dir()):
        digest = checksum(sql)
        if version not in already:
            pending.append((version, sql, digest))
        elif already[version] != digest:
            # The file changed after it was applied. The database is not what the
            # file now says it is, and re-running would not fix that.
            log.warning(
                "%s was modified after it was applied (recorded %s, file now %s) - "
                "the database does not match this file. Write a new migration instead.",
                version, already[version], digest,
            )

    if not pending:
        log.info("schema up to date (%d migration(s) already applied)", len(already))
        return 0

    for version, sql, digest in pending:
        if baseline:
            log.info("baseline: recording %s as applied WITHOUT running it", version)
        else:
            log.info("applying %s", version)
            conn.execute(sql)
        conn.execute(
            "INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)",
            (version, digest),
        )
        # One transaction per migration: a failure leaves every earlier migration
        # applied and recorded, so a re-run picks up exactly where it stopped.
        conn.commit()

    log.info("applied %d migration(s)", len(pending))
    return len(pending)


def main() -> None:
    parser = argparse.ArgumentParser(description="Apply pending database migrations.")
    parser.add_argument(
        "--baseline",
        action="store_true",
        help="record pending migrations as applied without running them, for a "
             "database whose schema was already created by other means",
    )
    parser.add_argument("--status", action="store_true", help="show state and exit")
    args = parser.parse_args()

    configure_logging()

    # autocommit=False: each migration needs its own explicit transaction.
    with connect(autocommit=False) as conn:
        if args.status:
            conn.execute(BOOTSTRAP_SQL)
            conn.commit()
            already = applied_versions(conn)
            for version, _ in discover(migrations_dir()):
                print(f"  {'applied' if version in already else 'PENDING':>7}  {version}")
            return

        # Serialise concurrent runners; released when the connection closes.
        conn.execute("SELECT pg_advisory_lock(%s)", (ADVISORY_LOCK_ID,))
        conn.commit()
        run(conn, baseline=args.baseline)


if __name__ == "__main__":
    main()
