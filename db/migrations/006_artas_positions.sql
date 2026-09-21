-- 006_artas_positions.sql
--
-- ARTAS (EUROCONTROL multi-sensor system track) historical positions.
--
-- Unlike aircraft_positions, this is never live-ingested: EUROCONTROL/NATS
-- ARTAS data is only available as an after-the-fact export (from Databricks),
-- requested for a specific time window and bounding area, and loaded by a
-- one-off import tool. This table exists so that history can be overlaid on
-- the map as a second, independent source ("what ATC actually saw") next to
-- FLARM/OGN ("what was actually broadcasting").
--
-- Columns mirror the decoded ASTERIX Cat 062 export closely rather than being
-- pre-trimmed to what the first import needs -- the source can't be re-pulled
-- casually, so fields with unclear use today are kept rather than discarded.
-- Comments give the originating CSV header for traceability. Units/semantics
-- not yet confirmed against real data are noted as such rather than assumed.

CREATE TABLE IF NOT EXISTS artas_positions (
    -- identity / time
    time                        timestamptz NOT NULL,  -- from TrackUpdateTime; hypertable partition column
    frame_time_of_day          text,                   -- xxx_frame_time, HH:MM:SS.ss, no date of its own
    track_time_of_day          text,                   -- 015_time, HH:MM:SS.ss, ASTERIX time of track info
    sic                         smallint,               -- 010_sic, sensor identification code
    track_number                integer,                -- 040_trkno
    flight_guid                 text,                   -- Flight_GUID
    flight_identifier           text,                   -- FlightIdentifier
    new_flight_flag              boolean,                -- NewFlightFlag (0/1)

    -- identity
    callsign                    text,                   -- 390_c_sign (blank when not received that cycle)
    ac_id                       text,                   -- 380_ac_id, e.g. 'GLGCA' -- callsign-bearing field, distinct from 390_c_sign
    callsign_validity           text,                   -- MODE_390_c_sign, e.g. 'V'
    mode_s_address               text,                   -- 380_md_S, hex string e.g. '0x404A59'
    aircraft_type                 text,                   -- 390_ac_typ, ICAO type designator

    -- position
    latitude                     double precision,       -- 105_lat, WGS84
    longitude                    double precision,       -- 105_long, WGS84
    geom                         geography(Point, 4326)
                                    GENERATED ALWAYS AS (
                                        CASE WHEN longitude IS NOT NULL AND latitude IS NOT NULL
                                             THEN ST_SetSRID(ST_MakePoint(longitude, latitude), 4326)::geography
                                        END
                                    ) STORED,
    x_m                           double precision,       -- 100_X_m, ARTAS system (stereographic) projection -- not WGS84, kept for fidelity only
    y_m                           double precision,       -- 100_Y_m, ARTAS system (stereographic) projection -- not WGS84, kept for fidelity only

    -- altitude / squawk
    mode_a                        text,                   -- 060_md_A, squawk: always 4 digits, 0-7 each (transponder-encoded, octal digits).
                                                              -- Source arrives as a decimal-formatted float (e.g. "22.00"); import
                                                              -- truncates the fraction and zero-pads to 4 chars ("0022"), matching
                                                              -- how ATC reads it. Stored as text, not a number: leading zeros are
                                                              -- significant and it is a display code, not a quantity.
    mode_c                        double precision,       -- 136_md_C, Mode C flight level
    calculated_height             double precision,       -- 135_calc_height, flight level
    selected_flight_level         double precision,       -- 380_SFL, from Mode S EHS
    mode_c_age                    double precision,       -- 295_mc_age, seconds since last Mode C report
    mode_a_age                    double precision,       -- 295_ma_age, seconds since last Mode A report
    mode_s_mb_age                 double precision,       -- 295_mds_mb_age, seconds
    mode_3a_history_1             text,                   -- M3A_1
    mode_3a_history_2             text,                   -- M3A_2
    mode_3a_history_3             text,                   -- M3A_3
    mode_3a_history_4             text,                   -- M3A_4
    mode_3a_history_5             text,                   -- M3A_5

    -- kinematics
    ground_speed_kt                double precision,       -- 380_Ground_Speed_knots
    calculated_ground_speed_kt     double precision,       -- xxx_calculated_ground_speed_knots
    tas_kt                          double precision,       -- 380_TAS_knots
    ias_kt                          double precision,       -- 380_IAS_knots
    mach                            double precision,       -- 380_Mach
    x_velocity_m_s                  double precision,       -- 185_X_Vel_m_s
    y_velocity_m_s                  double precision,       -- 185_Y_Vel_m_s
    rate_of_climb_fpm               double precision,       -- 220_rate_climb_ft_min
    barometric_vertical_rate_fpm    double precision,       -- 380_BVR_ft_min
    turn_direction                   text,                   -- 380_turn_direction
    turn_rate_deg_s                  double precision,       -- 380_TAR_d_s

    -- track quality / provenance of the fused position
    psr_age                          double precision,       -- 290_psr_age, seconds since last primary radar plot
    ssr_age                          double precision,       -- 290_ssr_age, seconds since last secondary radar plot
    mds_age                          double precision,       -- 290_mds_age, seconds since last Mode S plot
    coasting                          boolean,                -- 080_coast: blank or literal "COAST" (not Y/N like its neighbors below) -- no recent sensor update at all
    psr_stale                        boolean,                -- 080_psr_stale (Y/N)
    ssr_stale                        boolean,                -- 080_ssr_stale (Y/N)
    mds_stale                        boolean,                -- 080_mds_stale (Y/N)
    track_type                       text,                   -- 080_track_type: 'PSR' | 'MDS' | 'MDS_PSR'
                                                              -- drives which radar-*.svg icon the frontend draws:
                                                              -- PSR -> radar-primary, MDS -> radar-secondary,
                                                              -- MDS_PSR -> radar-combined

    -- import provenance
    reporting_sics                   text,                   -- RE_SICs
    source_filename                  text,                   -- Filename
    sector_name                      text,                   -- SectorName
    fir_name                         text,                   -- FIRName
    file_date                        date,                   -- FileDate
    load_time_utc                    timestamptz             -- LoadDateTimeUTC, when Databricks loaded the row
);

SELECT create_hypertable('artas_positions', 'time', if_not_exists => TRUE);

CREATE INDEX IF NOT EXISTS artas_positions_callsign_time_idx
    ON artas_positions (callsign, time DESC);
CREATE INDEX IF NOT EXISTS artas_positions_track_number_time_idx
    ON artas_positions (track_number, time DESC);
CREATE INDEX IF NOT EXISTS artas_positions_mode_s_address_time_idx
    ON artas_positions (mode_s_address, time DESC);
CREATE INDEX IF NOT EXISTS artas_positions_geom_idx
    ON artas_positions USING GIST (geom);

-- Same compression shape as aircraft_positions: chunks older than 7 days are
-- rewritten columnar, grouped by callsign to match "give me this aircraft's
-- ARTAS history" queries.
ALTER TABLE artas_positions SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'callsign',
    timescaledb.compress_orderby = 'time DESC'
);
SELECT add_compression_policy('artas_positions', INTERVAL '7 days', if_not_exists => TRUE);

-- No retention policy: this is historical-only data, requested and kept
-- deliberately; nothing here ages out on its own.
