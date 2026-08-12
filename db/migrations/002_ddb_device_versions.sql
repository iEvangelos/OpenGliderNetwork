-- 002_ddb_device_versions.sql
--
-- Temporal (slowly-changing-dimension) storage for the OGN device database.
--
-- The problem this solves: a glider registered to one owner today may be sold
-- tomorrow, and the registration itself can be reassigned. Joining positions to
-- a current-state table retroactively rewrites history - yesterday's flights
-- silently acquire today's owner. Joining to a versioned table with validity
-- intervals keeps each position resolving to the identity that was correct when
-- it was recorded.
--
-- The alternative - stamping registration onto every position row - was
-- rejected: it freezes a point-in-time claim into millions of immutable rows
-- that can never be corrected, and at the measured feed rate costs roughly
-- 29 GB/year of duplicated strings to avoid a join against a 36k-row table that
-- fits entirely in memory.
--
-- Usage:
--   SELECT p.*, d.registration, d.aircraft_model
--   FROM aircraft_positions p
--   LEFT JOIN ddb_device_versions d
--          ON d.device_id = p.address
--         AND p.time >= d.valid_from
--         AND (d.valid_to IS NULL OR p.time < d.valid_to);

CREATE TABLE IF NOT EXISTS ddb_device_versions (
    device_id       text        NOT NULL,   -- 6-char uppercase hex, matches aircraft_positions.address
    valid_from      timestamptz NOT NULL,   -- 0001-01-01 on the very first import; see below
    valid_to        timestamptz,            -- NULL means this is the current version

    device_type     text,                   -- 'F' FLARM, 'O' OGN tracker, 'I' ICAO
    aircraft_model  text,
    registration    text,
    cn              text,                   -- competition number
    tracked         boolean,                -- source is 'Y'/'N'
    identified      boolean,                -- source is 'Y'/'N'
    aircraft_type   smallint,

    -- Hash of the identity fields. The daily sync compares this rather than
    -- every column, so an unchanged device costs one index lookup and no write.
    content_hash    text        NOT NULL,

    first_imported  timestamptz NOT NULL DEFAULT now(),

    PRIMARY KEY (device_id, valid_from)
);

-- At most one open version per device. This is the invariant the sync depends
-- on: it closes the open version, then opens one for every device that now has
-- none. Without this constraint a half-failed run could leave two open versions
-- and silently duplicate every joined row.
CREATE UNIQUE INDEX IF NOT EXISTS ddb_device_versions_one_current_idx
    ON ddb_device_versions (device_id) WHERE valid_to IS NULL;

-- Supports the temporal join above: find the version covering a given instant.
CREATE INDEX IF NOT EXISTS ddb_device_versions_lookup_idx
    ON ddb_device_versions (device_id, valid_from DESC);

-- Current state, for callers that genuinely want "as of now" and not a
-- historical lookup - the live map, for one.
CREATE OR REPLACE VIEW ddb_devices_current AS
    SELECT device_id, device_type, aircraft_model, registration, cn,
           tracked, identified, aircraft_type, valid_from
    FROM ddb_device_versions
    WHERE valid_to IS NULL;

-- The first import backdates valid_from to the earliest representable timestamp
-- (0001-01-01, Python's datetime.min) rather than the import time, so positions
-- captured before device tracking began still resolve to an identity instead of
-- falling off the bottom of every join. We do not know when those facts became
-- true, only that they were true by the first import.

-- Supersedes the flat ddb_devices table from migration 001. Safe to drop: no
-- code path ever wrote to it - the old capture script only ever wrote a JSON
-- file to disk - so it has been empty since it was created.
DROP TABLE IF EXISTS ddb_devices;
