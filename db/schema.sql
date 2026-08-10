-- FLARM/OGN tracking database schema
--
-- Decisions this reflects (see conversation on feature/docker-setup):
--   - Only "position" / "position_weather" beacons are stored (status/server/
--     comment beacons are parsed but not persisted).
--   - aircraft_positions uses fully explicit, typed columns (no JSONB catch-all).
--   - Ground receivers get their own small "current state" table, upserted
--     from the beacon_type = 'receiver' position beacons that already flow
--     through the feed.
--   - ddb_devices mirrors the OGN device database (identity lookups), fully
--     refreshed on each ogn_device_db_capture.py run.
--
-- No foreign keys between these tables on purpose: the live beacon stream,
-- the DDB refresh, and receiver sightings all arrive independently and out
-- of order relative to each other. Enforcing FKs here would mean a beacon
-- from an aircraft/receiver we haven't "met" yet could fail to insert and
-- take down ingestion. We join at query time instead.

CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS timescaledb;


-- ============================================================================
-- aircraft_positions: the core time-series table. One row per position
-- report (aircraft OR receiver - receivers show up here too, with
-- beacon_type = 'receiver', since that's how their locations arrive).
-- ============================================================================

CREATE TABLE aircraft_positions (
    time                    timestamptz NOT NULL,      -- beacon's own timestamp
    received_at             timestamptz,                -- when our client saw it (reference_timestamp)

    -- identity / equipment
    address                 text NOT NULL,               -- hex device id, e.g. 'DDDD77'
    address_type            smallint,
    beacon_type             text,                        -- 'flarm', 'fanet', 'pilot_aware', 'receiver', 'unknown', ...
                                                           -- this is your "equipment type" filter
    aircraft_type           smallint,                    -- OGN aircraft type code (glider, tow plane, powered, ...)
    name                    text,                        -- raw sender callsign, e.g. 'FLRDDDD77'
    dstcall                 text,
    receiver_name           text,                        -- which ground station heard this
    relay                   text,

    -- position (raw values, as parsed)
    latitude                double precision,
    longitude               double precision,
    -- derived PostGIS point, kept in sync automatically from lat/lon above.
    -- this is what enables spatial queries (bounding box, distance, etc.)
    -- and gets a GIST index below.
    geom                    geography(Point, 4326)
                                GENERATED ALWAYS AS (
                                    CASE WHEN longitude IS NOT NULL AND latitude IS NOT NULL
                                         THEN ST_SetSRID(ST_MakePoint(longitude, latitude), 4326)::geography
                                    END
                                ) STORED,
    altitude                double precision,            -- meters
    track                   smallint,                    -- degrees
    ground_speed            double precision,            -- km/h
    climb_rate              double precision,            -- m/s
    turn_rate               double precision,            -- deg/s

    -- misc telemetry
    flight_level            double precision,
    signal_quality          double precision,            -- dB
    signal_power            double precision,
    error_count             integer,
    frequency_offset        double precision,            -- kHz
    gps_quality             text,
    symboltable             text,
    symbolcode              text,
    no_tracking             boolean,                      -- source field is "no-tracking" (hyphen isn't valid SQL)
    stealth                 boolean,
    real_address            text,
    software_version        text,
    hardware_version        text,
    user_comment            text,
    raw_message             text,                         -- original APRS line - cheap insurance since we're not keeping jsonl

    -- weather fields: only populated on position_weather beacons (weather stations)
    wind_direction          integer,
    wind_speed              double precision,
    wind_speed_peak         double precision,
    temperature             double precision,
    rainfall_1h             double precision,
    rainfall_24h            double precision,
    humidity                double precision,
    barometric_pressure     double precision
);

-- Turns this into a TimescaleDB hypertable: Postgres will physically
-- partition the table into "chunks" by time behind the scenes. All the
-- SQL above still just looks like one normal table.
SELECT create_hypertable('aircraft_positions', 'time');

-- Query patterns we're optimizing for: "this aircraft's track over time",
-- "everything of this equipment type in a time range", "everything of this
-- aircraft type", and spatial lookups for the map.
CREATE INDEX ON aircraft_positions (address, time DESC);
CREATE INDEX ON aircraft_positions (beacon_type, time DESC);
CREATE INDEX ON aircraft_positions (aircraft_type, time DESC);
CREATE INDEX ON aircraft_positions USING GIST (geom);

-- Compression: chunks older than 7 days get rewritten in compressed
-- columnar form. segmentby='address' groups each aircraft's rows together
-- within a compressed chunk, which matches "give me this aircraft's
-- history" style queries well; orderby keeps time-ordered scans efficient.
ALTER TABLE aircraft_positions SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'address',
    timescaledb.compress_orderby = 'time DESC'
);
SELECT add_compression_policy('aircraft_positions', INTERVAL '7 days');

-- No retention/drop policy: keeping all history indefinitely for now,
-- per the "no auto-drop" decision. Easy to add a retention policy later
-- with drop_chunks / add_retention_policy() if that changes.


-- ============================================================================
-- receivers: current known state of each ground station (one row per
-- receiver, kept up to date via upsert). This is what the map queries for
-- "show me all the ground receivers" - fast, regardless of how much
-- history has piled up in aircraft_positions.
-- ============================================================================

CREATE TABLE receivers (
    name            text PRIMARY KEY,
    latitude        double precision,
    longitude       double precision,
    geom            geography(Point, 4326)
                        GENERATED ALWAYS AS (
                            CASE WHEN longitude IS NOT NULL AND latitude IS NOT NULL
                                 THEN ST_SetSRID(ST_MakePoint(longitude, latitude), 4326)::geography
                            END
                        ) STORED,
    altitude        double precision,
    first_seen      timestamptz NOT NULL,
    last_seen       timestamptz NOT NULL
);

CREATE INDEX ON receivers USING GIST (geom);


-- ============================================================================
-- ddb_devices: mirror of the OGN device database (identity lookups).
-- Fully refreshed on each ogn_device_db_capture.py run - see notes when we update
-- that script: simplest safe approach is TRUNCATE + bulk insert inside one
-- transaction, so this table always exactly mirrors the upstream snapshot.
-- ============================================================================

CREATE TABLE ddb_devices (
    device_id       text PRIMARY KEY,      -- hex id, matches aircraft_positions.address (case needs normalizing - see note below)
    device_type     text,                   -- 'F' (FLARM), 'O' (OGN tracker), 'I' (ICAO), ...
    aircraft_model  text,
    registration    text,
    cn              text,                   -- competition number
    tracked         boolean,
    identified      boolean,
    aircraft_type   smallint,
    refreshed_at    timestamptz NOT NULL DEFAULT now()
);

-- Note for later: DDB device_id values are zero-padded hex (e.g. '000000'),
-- and aircraft_positions.address values come straight from the APRS stream
-- (e.g. 'DDDD77'). Both are 6-char hex, but casing/padding should be
-- normalized (e.g. UPPER()) on both sides when joining.
