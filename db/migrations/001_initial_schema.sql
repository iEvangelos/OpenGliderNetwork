-- 001_initial_schema.sql
--
-- FLARM/OGN tracking database schema.
--
-- Every statement here is idempotent (IF NOT EXISTS / if_not_exists => TRUE) so
-- this migration can be applied to a database that already had the pre-migration
-- db/schema.sql loaded into it, without erroring and without duplicating objects.
-- Later migrations don't need that property - the runner guarantees each file
-- runs exactly once - but the first one does, because databases already exist.
--
-- Design notes:
--   - Only "position" / "position_weather" beacons are stored. Status, server and
--     comment beacons are parsed but not persisted.
--   - Fully explicit typed columns, no JSONB catch-all.
--   - No foreign keys between these tables on purpose: the live beacon stream, the
--     DDB refresh and receiver sightings all arrive independently and out of order.
--     An FK would let a beacon from an aircraft we haven't "met" yet fail to insert
--     and take down ingestion. We join at query time instead.

CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS timescaledb;


-- ============================================================================
-- aircraft_positions: the core time-series table. One row per position report
-- per receiving ground station - the same fix heard by three receivers is three
-- rows. Measured duplication is ~1.69 receivers per fix, so roughly 40% of rows
-- are duplicate views of the same moment. That is deliberate (it's the only
-- record of which stations heard what); consumers deduplicate at query time.
-- ============================================================================

CREATE TABLE IF NOT EXISTS aircraft_positions (
    time                    timestamptz NOT NULL,       -- beacon's own timestamp; see note below
    received_at             timestamptz,                -- when our client read it off the socket

    -- identity / equipment
    address                 text NOT NULL,              -- hex device id, e.g. 'DDDD77'
    address_type            smallint,                   -- 1=ICAO, 2=FLARM, 3=OGN
    beacon_type             text,                       -- 'flarm', 'fanet', 'pilot_aware', 'receiver', 'unknown', ...
    aircraft_type           smallint,                   -- OGN aircraft type code
    name                    text,                       -- raw sender callsign, e.g. 'FLRDDDD77'
    dstcall                 text,
    receiver_name           text,                       -- which ground station heard this
    relay                   text,

    -- position
    latitude                double precision,
    longitude               double precision,
    geom                    geography(Point, 4326)
                                GENERATED ALWAYS AS (
                                    CASE WHEN longitude IS NOT NULL AND latitude IS NOT NULL
                                         THEN ST_SetSRID(ST_MakePoint(longitude, latitude), 4326)::geography
                                    END
                                ) STORED,
    altitude                double precision,           -- meters
    track                   smallint,                   -- degrees
    ground_speed            double precision,           -- km/h
    climb_rate              double precision,           -- m/s
    turn_rate               double precision,           -- deg/s

    -- telemetry
    flight_level            double precision,           -- parser emits this as a string; cast on insert
    signal_quality          double precision,           -- dB
    signal_power            double precision,
    error_count             integer,
    frequency_offset        double precision,           -- kHz
    gps_quality             text,
    symboltable             text,
    symbolcode              text,
    no_tracking             boolean,                    -- parser key is "no-tracking"
    stealth                 boolean,
    real_address            text,
    software_version        text,                       -- parser float()s this; "6.10" arrives as 6.1
    hardware_version        text,
    user_comment            text,
    raw_message             text,                       -- ~38% of row size; see docs/PLAN.md phase 5

    -- weather fields: only populated on position_weather beacons
    wind_direction          integer,
    wind_speed              double precision,           -- km/h
    wind_speed_peak         double precision,           -- km/h
    temperature             double precision,           -- celsius
    rainfall_1h             double precision,           -- mm
    rainfall_24h            double precision,           -- mm
    humidity                double precision,           -- fraction, 0-1
    barometric_pressure     double precision            -- TENTHS of hPa: 10201 = 1020.1 hPa
);

-- Note on "time": APRS packets carry only HHMMSS, never a date. The parser builds
-- the date from receipt time and shifts a day if the result lands more than 12h
-- either side of it. That is correct for normal and midnight-rollover cases, but a
-- beacon delayed more than 12h comes out exactly 24h wrong - and always lands in
-- the future. The ingester clamps on that, which is why received_at is kept.

SELECT create_hypertable('aircraft_positions', 'time', if_not_exists => TRUE);

CREATE INDEX IF NOT EXISTS aircraft_positions_address_time_idx
    ON aircraft_positions (address, time DESC);
CREATE INDEX IF NOT EXISTS aircraft_positions_beacon_type_time_idx
    ON aircraft_positions (beacon_type, time DESC);
CREATE INDEX IF NOT EXISTS aircraft_positions_aircraft_type_time_idx
    ON aircraft_positions (aircraft_type, time DESC);
CREATE INDEX IF NOT EXISTS aircraft_positions_geom_idx
    ON aircraft_positions USING GIST (geom);

-- Chunks older than 7 days get rewritten in compressed columnar form.
-- segmentby='address' groups each aircraft's rows together, matching
-- "give me this aircraft's history" queries.
ALTER TABLE aircraft_positions SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'address',
    timescaledb.compress_orderby = 'time DESC'
);
SELECT add_compression_policy('aircraft_positions', INTERVAL '7 days', if_not_exists => TRUE);

-- No retention policy: keeping all history, per the "keep everything" decision.


-- ============================================================================
-- receivers: current known state of each ground station, upserted from the
-- beacon_type='receiver' position beacons already flowing through the feed.
-- last_seen tracks RECEIPT time, not beacon time - a station replaying a cached
-- beacon from three hours ago is still online now.
-- ============================================================================

CREATE TABLE IF NOT EXISTS receivers (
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

CREATE INDEX IF NOT EXISTS receivers_geom_idx ON receivers USING GIST (geom);


-- ============================================================================
-- ddb_devices: mirror of the OGN device database (identity lookups).
--
-- NOTE: this is the flat, current-state-only shape. Phase 1 replaces it with
-- ddb_device_versions (valid_from / valid_to) so a position resolves to the
-- registration that was correct AT THAT TIME rather than the current one.
-- Nothing writes to this table yet.
-- ============================================================================

CREATE TABLE IF NOT EXISTS ddb_devices (
    device_id       text PRIMARY KEY,       -- 6-char uppercase hex, same form as aircraft_positions.address
    device_type     text,                   -- 'F' (FLARM), 'O' (OGN tracker), 'I' (ICAO)
    aircraft_model  text,
    registration    text,
    cn              text,                   -- competition number
    tracked         boolean,                -- source is 'Y'/'N', converted on load
    identified      boolean,                -- source is 'Y'/'N', converted on load
    aircraft_type   smallint,
    refreshed_at    timestamptz NOT NULL DEFAULT now()
);
