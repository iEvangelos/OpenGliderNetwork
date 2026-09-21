-- 007_artas_imports.sql
--
-- Makes ARTAS imports repeatable: a ledger of which files have been loaded,
-- and a uniqueness guard on the positions themselves.
--
-- The two do different jobs and neither replaces the other. The ledger stops
-- the same file being loaded twice - the realistic mistake, since the import
-- is a person dropping CSVs in a folder. The unique index stops two
-- *different* files whose time ranges overlap from double-inserting the same
-- fixes, which no amount of per-file bookkeeping can catch.


-- ============================================================================
-- artas_imports: one row per successfully imported file.
--
-- Deliberately shaped like schema_migrations (name + checksum + applied time):
-- same problem, same answer. The hash is what makes it trustworthy - a file
-- that was edited and re-dropped has a different hash and is treated as new,
-- while a rename of identical content is still recognised as already loaded.
-- ============================================================================

CREATE TABLE IF NOT EXISTS artas_imports (
    filename        text NOT NULL,
    content_sha256  text PRIMARY KEY,       -- content, not name, is the identity
    row_count       integer NOT NULL,       -- rows actually inserted, after the bbox filter
    rows_in_file    integer NOT NULL,       -- rows read, before it
    earliest        timestamptz,            -- time span covered, for "have I already
    latest          timestamptz,            -- got this window?" questions
    imported_at     timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS artas_imports_filename_idx ON artas_imports (filename);


-- ============================================================================
-- One fix per track per instant.
--
-- (time, track_number) is the natural key: an ARTAS system track number
-- identifies one tracked aircraft, and it can only be in one place at a given
-- instant. Verified against the first real export - 778 rows, 778 distinct
-- pairs.
--
-- time has to be the leading column regardless: TimescaleDB requires the
-- partitioning column in every unique index on a hypertable.
--
-- Note for whoever imports into an already-compressed chunk: ARTAS data is
-- historical, so it usually lands beyond the 7-day compression policy set in
-- 006. TimescaleDB decompresses the affected segments to enforce this, which
-- is slower than an uncompressed insert but correct. That cost was accepted
-- deliberately in exchange for the guarantee.
-- ============================================================================

CREATE UNIQUE INDEX IF NOT EXISTS artas_positions_time_track_idx
    ON artas_positions (time, track_number);
