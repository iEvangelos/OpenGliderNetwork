"""Tests for the migration runner.

The most valuable one here is test_migrations_build_a_database_from_scratch: it
creates an empty database and applies every migration to it. That is the property
that keeps a fresh install and a long-running production database converging on
the same schema, and it gets harder to verify by hand with every migration added.
"""

import logging
import os

import pytest

from ogn_utilities import migrate
from ogn_utilities.db import connect, connection_kwargs

SCRATCH_DB = "ogn_migration_test"


@pytest.fixture
def scratch_db(db_conn):
    """An empty database, dropped afterwards."""
    import psycopg

    db_conn.execute(f"DROP DATABASE IF EXISTS {SCRATCH_DB}")
    db_conn.execute(f"CREATE DATABASE {SCRATCH_DB}")
    conn = psycopg.connect(**{**connection_kwargs(), "dbname": SCRATCH_DB}, autocommit=False)
    try:
        yield conn
    finally:
        conn.close()
        db_conn.execute(f"DROP DATABASE IF EXISTS {SCRATCH_DB} WITH (FORCE)")


# --------------------------------------------------------------------------
# Discovery and checksums
# --------------------------------------------------------------------------

def test_migrations_are_discovered_in_filename_order():
    versions = [version for version, _ in migrate.discover(migrate.migrations_dir())]
    assert versions == sorted(versions)
    assert versions[0] == "001_initial_schema"


def test_checksum_is_stable_and_sensitive():
    assert migrate.checksum("SELECT 1") == migrate.checksum("SELECT 1")
    assert migrate.checksum("SELECT 1") != migrate.checksum("SELECT 2")


def test_migrations_dir_can_be_overridden(tmp_path, monkeypatch):
    (tmp_path / "001_x.sql").write_text("SELECT 1")
    monkeypatch.setenv("OGN_MIGRATIONS_DIR", str(tmp_path))
    assert migrate.migrations_dir() == tmp_path
    assert [v for v, _ in migrate.discover(tmp_path)] == ["001_x"]


def test_missing_migrations_dir_is_an_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        migrate.discover(tmp_path / "nope")


# --------------------------------------------------------------------------
# Applying
# --------------------------------------------------------------------------

def test_migrations_build_a_database_from_scratch(scratch_db):
    """A fresh install must land exactly where a migrated database is."""
    applied = migrate.run(scratch_db)
    assert applied == len(migrate.discover(migrate.migrations_dir()))

    tables = {
        row[0] for row in scratch_db.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"
        ).fetchall()
    }
    assert {"aircraft_positions", "receivers", "ddb_device_versions"} <= tables
    # Superseded by 002 - a fresh database must not resurrect it.
    assert "ddb_devices" not in tables

    hypertables = {
        row[0] for row in scratch_db.execute(
            "SELECT hypertable_name FROM timescaledb_information.hypertables"
        ).fetchall()
    }
    assert "aircraft_positions" in hypertables


def test_applying_twice_is_a_no_op(scratch_db):
    migrate.run(scratch_db)
    assert migrate.run(scratch_db) == 0


def test_baseline_records_without_running(scratch_db):
    """For a database whose schema already exists by other means."""
    migrate.run(scratch_db, baseline=True)
    tables = {
        row[0] for row in scratch_db.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"
        ).fetchall()
    }
    assert "aircraft_positions" not in tables      # nothing was executed
    assert migrate.run(scratch_db) == 0            # but everything is recorded


def test_editing_an_applied_migration_warns(scratch_db, tmp_path, monkeypatch, caplog):
    """Silent drift between the file and the database is the failure to avoid."""
    migration = tmp_path / "001_thing.sql"
    migration.write_text("CREATE TABLE thing (id int)")
    monkeypatch.setenv("OGN_MIGRATIONS_DIR", str(tmp_path))

    migrate.run(scratch_db)
    migration.write_text("CREATE TABLE thing (id int, extra text)")

    with caplog.at_level(logging.WARNING):
        assert migrate.run(scratch_db) == 0        # must not re-run it
    assert "modified after it was applied" in caplog.text


def test_a_failing_migration_leaves_earlier_ones_applied(scratch_db, tmp_path, monkeypatch):
    """A partial failure must be resumable, not require starting over."""
    (tmp_path / "001_ok.sql").write_text("CREATE TABLE ok (id int)")
    (tmp_path / "002_broken.sql").write_text("THIS IS NOT SQL")
    monkeypatch.setenv("OGN_MIGRATIONS_DIR", str(tmp_path))

    with pytest.raises(Exception):
        migrate.run(scratch_db)
    scratch_db.rollback()

    applied = set(migrate.applied_versions(scratch_db))
    assert "001_ok" in applied
    assert "002_broken" not in applied

    # Fixing the broken one and re-running picks up exactly where it stopped.
    (tmp_path / "002_broken.sql").write_text("CREATE TABLE fixed (id int)")
    assert migrate.run(scratch_db) == 1
