-- 008_adsbfi_identity.sql
--
-- Identity columns for positions that arrive with their identity attached.
--
-- OGN beacons carry only a hex device address; who the aircraft is comes from
-- the device database, joined at query time. ADS-B traffic polled from adsb.fi
-- (ogn-adsbfi-poll) is the opposite case: the OGN registry is a glider
-- registry and has almost none of it, but each fix arrives already carrying a
-- registration, a flight callsign, an ICAO type designator and a squawk.
-- Without somewhere to put them every airliner on the map is a bare hex code.
--
-- Stored per fix rather than in a side table because they genuinely vary per
-- fix: a callsign changes between legs, a squawk changes mid-flight, and
-- playback has to show what was being transmitted at that moment - the same
-- reason ddb_device_versions is temporal rather than current-state.
--
-- NULL for every OGN-sourced row; the API prefers the device database where it
-- has an answer and falls back to these. Nullable with no default, which
-- TimescaleDB applies as a catalog change on compressed chunks too - no
-- rewrite of existing data.

ALTER TABLE aircraft_positions ADD COLUMN IF NOT EXISTS registration   text;
ALTER TABLE aircraft_positions ADD COLUMN IF NOT EXISTS callsign       text;
ALTER TABLE aircraft_positions ADD COLUMN IF NOT EXISTS icao_type      text;
ALTER TABLE aircraft_positions ADD COLUMN IF NOT EXISTS squawk         text;

COMMENT ON COLUMN aircraft_positions.registration IS
    'Registration as transmitted with the fix (adsb.fi). NULL for OGN rows, '
    'whose identity comes from ddb_device_versions instead.';
COMMENT ON COLUMN aircraft_positions.callsign IS
    'Flight callsign as transmitted, e.g. EZY647N. Varies per flight.';
COMMENT ON COLUMN aircraft_positions.icao_type IS
    'ICAO aircraft type designator, e.g. A20N.';
COMMENT ON COLUMN aircraft_positions.squawk IS
    'Mode A code, four octal digits as text so leading zeros survive.';
