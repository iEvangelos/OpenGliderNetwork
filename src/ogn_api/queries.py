"""SQL for the read-only API.

All query construction lives here rather than in the route handlers, so the
rules that must hold everywhere - privacy filtering, the temporal device
database join, deduplicating the same fix heard by several receivers - are
stated once.
"""

from datetime import datetime, timedelta
from typing import Any

# The same fix is heard by an average of 1.5 ground stations, so raw rows
# overstate distinct positions by half. Painting them unfiltered makes aircraft
# stack and jitter, so every position query deduplicates, preferring the copy
# with the strongest signal.
DEDUPE_ORDER = "ORDER BY address, bucket, signal_quality DESC NULLS LAST"

# Beacons carry per-transmission opt-out flags, and the device database carries
# a per-device one. Honouring them is the price of admission to the OGN feed.
# Applied at the API rather than at ingest so the policy stays adjustable
# without re-capturing, and so a device that flips its flag is retroactively
# respected.
PRIVACY_FILTER = """
    p.no_tracking IS NOT TRUE
    AND p.stealth IS NOT TRUE
    AND (d.tracked IS NOT FALSE)
"""

# Joins a position to the device identity that was correct AT THE TIME of the
# position, not the identity that is current now. A glider sold last week must
# not retroactively rewrite the ownership of the flights before the sale.
DDB_JOIN = """
    LEFT JOIN ddb_device_versions d
           ON d.device_id = p.address
          AND p.time >= d.valid_from
          AND (d.valid_to IS NULL OR p.time < d.valid_to)
"""

# beacon_type cannot distinguish ADS-B: the parser maps OGADSB, OGADSL and plain
# APRS all to 'unknown', which in a recent six-hour window was 634, 7 and 58
# aircraft lumped together. dstcall is the only field that separates them, so
# the transmission source is derived here rather than leaving the frontend to
# reimplement the mapping.
SOURCE_EXPR = """
    CASE p.dstcall
        WHEN 'OGADSB'  THEN 'ADS-B'
        WHEN 'OGADSL'  THEN 'ADS-L'
        WHEN 'APRS'    THEN 'APRS'
        WHEN 'OGFLR'   THEN 'FLARM'
        WHEN 'OGFLR6'  THEN 'FLARM'
        WHEN 'OGFLR7'  THEN 'FLARM'
        WHEN 'OGPAW'   THEN 'PilotAware'
        WHEN 'OGNSKY'  THEN 'SafeSky'
        WHEN 'OGNFNT'  THEN 'FANET'
        WHEN 'OGNTRK'  THEN 'OGN tracker'
        WHEN 'OGNAVI'  THEN 'Naviter'
        WHEN 'OGFLYM'  THEN 'FlyMaster'
        WHEN 'OGCAPT'  THEN 'Capturs'
        WHEN 'OGLT24'  THEN 'LT24'
        WHEN 'OGNMTK'  THEN 'MicroTrak'
        WHEN 'OGSKYL'  THEN 'Skylines'
        WHEN 'OGSPID'  THEN 'Spider'
        WHEN 'OGSPOT'  THEN 'SPOT'
        WHEN 'OGNINRE' THEN 'InReach'
        -- Not an OGN dstcall: written by ogn-adsbfi-poll for traffic polled
        -- from adsb.fi. Its own label rather than folded into 'ADS-B', because
        -- the same aircraft often arrives through OGN's relay too, and which
        -- network heard it is the comparison worth being able to filter on.
        WHEN 'ADSBFI'  THEN 'adsb.fi'
        ELSE 'Other'
    END AS source
"""

# Devices frequently transmit aircraft_type 0, 10 or 14 - codes that are
# "unknown" or unallocated in the OGN specification, and which in practice carry
# a mix of gliders, Cessnas and helicopters, so nothing useful can be inferred
# from them. Where the device is in the registry, the registry's classification
# is strictly better: of 128 aircraft seen over twelve hours, 8 transmitted a
# useless code and the registry correctly classified every one of them (Arcus T,
# Ventus 2cxT, Ventus 3F, JS-1, SF-25, Astir CS, Ka-6) as gliders.
#
# Class is not identity, so this applies even to devices that opted out of
# identification - it says what kind of aircraft, never which one.
RESOLVED_AIRCRAFT_TYPE = """
    CASE
        WHEN d.aircraft_type IS NOT NULL AND d.aircraft_type NOT IN (0, 10, 14)
            THEN d.aircraft_type
        ELSE p.aircraft_type
    END AS aircraft_type
"""

# Identity is nulled rather than the row dropped when a device opts out of
# identification: the aircraft is still tracked and still drawn, it is just
# anonymous.
#
# The registry is preferred where it has an answer; otherwise the identity the
# fix itself carried (adsb.fi traffic, migration 008), since the OGN registry
# holds almost no ICAO traffic and an airliner would otherwise be a bare hex
# code. The opt-out still covers both: a device that withheld identity in the
# registry is not re-identified by what it transmits.
IDENTITY_COLUMNS = """
    CASE WHEN d.identified IS FALSE THEN NULL ELSE COALESCE(d.registration, p.registration) END AS registration,
    CASE WHEN d.identified IS FALSE THEN NULL ELSE d.cn END AS competition_number,
    CASE WHEN d.identified IS FALSE THEN NULL ELSE COALESCE(d.aircraft_model, p.icao_type) END AS aircraft_model,
    CASE WHEN d.identified IS FALSE THEN NULL ELSE p.callsign END AS callsign,
    CASE WHEN d.identified IS FALSE THEN NULL ELSE p.squawk END AS squawk,
    COALESCE(d.identified, TRUE) AS identified
"""

# Resolution is chosen from the length of the requested range, not by the
# caller. A peak hour holds ~189k distinct fixes; unbucketed, one hour is
# roughly 19 MB of JSON and twelve hours is millions of points. The browser
# cannot receive raw playback data at this volume, so the server decides.
RESOLUTION_LADDER: tuple[tuple[timedelta, timedelta], ...] = (
    (timedelta(minutes=15), timedelta(seconds=1)),
    (timedelta(hours=1), timedelta(seconds=5)),
    (timedelta(hours=6), timedelta(seconds=15)),
    (timedelta(days=1), timedelta(seconds=60)),
)
COARSEST_RESOLUTION = timedelta(seconds=300)


def resolution_for(span: timedelta) -> timedelta:
    for limit, resolution in RESOLUTION_LADDER:
        if span <= limit:
            return resolution
    return COARSEST_RESOLUTION


LIVE_SQL = f"""
    WITH latest AS (
        -- DISTINCT ON over (address, time DESC) lets TimescaleDB use a SkipScan:
        -- it jumps to the newest row per address instead of scanning the window,
        -- so cost tracks the number of aircraft rather than the size of the
        -- table. Measured at ~1ms for 156 aircraft.
        SELECT DISTINCT ON (address)
               address, time, received_at, latitude, longitude, altitude,
               track, ground_speed, climb_rate, aircraft_type, beacon_type,
               dstcall, receiver_name, no_tracking, stealth,
               registration, callsign, icao_type, squawk
        FROM aircraft_positions
        WHERE time > now() - %(window)s::interval
          AND address IS NOT NULL
          AND latitude IS NOT NULL AND longitude IS NOT NULL
        ORDER BY address, time DESC
    )
    SELECT p.address, p.time, p.latitude, p.longitude, p.altitude, p.track,
           p.ground_speed, p.climb_rate, p.beacon_type,
           p.receiver_name,
           {RESOLVED_AIRCRAFT_TYPE},
           {SOURCE_EXPR},
           {IDENTITY_COLUMNS}
    FROM latest p
    {DDB_JOIN}
    WHERE {PRIVACY_FILTER}
    ORDER BY p.address
"""

RECEIVERS_SQL = """
    SELECT name, latitude, longitude, altitude, first_seen, last_seen,
           last_seen > now() - %(online_window)s::interval AS online
    FROM receivers
    WHERE latitude IS NOT NULL AND longitude IS NOT NULL
    ORDER BY name
"""

# No retention policy on aircraft_positions (see db/migrations/001), so the
# earliest row is the true start of history, not a rolling window edge.
#
# GREATEST/LEAST rather than a UNION of the two tables: same reasoning as
# COVERAGE_DAYS_SQL below (ARTAS is a manually requested, after-the-fact
# import that routinely covers days outside anything OGN captured) - a picker
# whose default range is capped at aircraft_positions' own latest would
# silently exclude a newer ARTAS-only import from ever being the default "to".
# Postgres's GREATEST/LEAST ignore a NULL input rather than propagating it, so
# one table being empty still yields the other table's bound rather than NULL.
AVAILABILITY_SQL = """
    SELECT
        LEAST((SELECT min(time) FROM aircraft_positions), (SELECT min(time) FROM artas_positions)) AS earliest,
        GREATEST((SELECT max(time) FROM aircraft_positions), (SELECT max(time) FROM artas_positions)) AS latest
"""

# Which days actually hold positions, for greying out empty dates in the
# playback picker. min/max alone cannot do that: capture has real holes inside
# its own span (an ingester stopped overnight leaves a day with nothing), and a
# picker offering those dates sends the reader to an empty map with no
# explanation. One row per day, so this stays small however long capture runs.
#
# Unioned with artas_positions: ARTAS is a manually requested, after-the-fact
# import, so its days routinely fall outside anything OGN ever captured (or
# fall on a day OGN's ingester happened to be down) - a picker driven by
# aircraft_positions alone would grey out a day that has ARTAS data to show.
COVERAGE_DAYS_SQL = """
    SELECT DISTINCT date_trunc('day', time)::date AS day
    FROM aircraft_positions
    UNION
    SELECT DISTINCT date_trunc('day', time)::date AS day
    FROM artas_positions
    ORDER BY day
"""

# Bounding box is applied on the generated geography column so the GIST index
# can be used. Passing NULLs disables it.
BBOX_PREDICATE = """
    AND (%(west)s::float8 IS NULL OR p.geom && ST_MakeEnvelope(
            %(west)s, %(south)s, %(east)s, %(north)s, 4326)::geography)
"""

PLAYBACK_SQL = f"""
    WITH bucketed AS (
        SELECT DISTINCT ON (address, time_bucket(%(resolution)s::interval, time))
               time_bucket(%(resolution)s::interval, time) AS bucket,
               address, time, latitude, longitude, altitude, track,
               ground_speed, climb_rate, aircraft_type, beacon_type, dstcall,
               no_tracking, stealth, registration, callsign, icao_type, squawk
        FROM aircraft_positions p
        WHERE time >= %(start)s AND time < %(end)s
          AND address IS NOT NULL
          AND latitude IS NOT NULL AND longitude IS NOT NULL
          {BBOX_PREDICATE}
        {DEDUPE_ORDER}
    ),
    segmented AS (
        -- An aircraft that goes quiet and comes back is a new flight, not one
        -- flight with a straight line drawn across the county. A touch-and-go
        -- never produces a gap - the transmitter keeps running - so this
        -- threshold is really guarding against coverage dropouts mid-flight,
        -- which is why it is generous.
        SELECT *,
               SUM(new_flight) OVER (PARTITION BY address ORDER BY bucket)
                   AS flight_seq
        FROM (
            SELECT *,
                   CASE
                       WHEN LAG(bucket) OVER (PARTITION BY address ORDER BY bucket) IS NULL
                         OR bucket - LAG(bucket) OVER (PARTITION BY address ORDER BY bucket)
                            > %(gap)s::interval
                       THEN 1 ELSE 0
                   END AS new_flight
            FROM bucketed
        ) marked
    )
    SELECT p.bucket, p.address, p.time, p.latitude, p.longitude, p.altitude,
           p.track, p.ground_speed, p.climb_rate,
           p.beacon_type, p.flight_seq,
           {RESOLVED_AIRCRAFT_TYPE},
           {SOURCE_EXPR},
           {IDENTITY_COLUMNS}
    FROM segmented p
    {DDB_JOIN}
    WHERE {PRIVACY_FILTER}
    ORDER BY p.address, p.bucket
    LIMIT %(limit)s
"""

# DISTINCT ON (p.time) is the single-address form of DEDUPE_ORDER: one fix can
# only be at one place, so two rows sharing an address and a time are the same
# transmission heard twice. Measured duplication on this capture runs from 1.0x
# to 3.55x per aircraft, so undeduplicated the LIMIT can spend two thirds of a
# track's budget redrawing the same points.
AIRCRAFT_SQL = f"""
    SELECT DISTINCT ON (p.time)
           p.time, p.latitude, p.longitude, p.altitude, p.track, p.ground_speed,
           p.climb_rate, p.receiver_name, p.beacon_type,
           {RESOLVED_AIRCRAFT_TYPE},
           {SOURCE_EXPR},
           {IDENTITY_COLUMNS}
    FROM aircraft_positions p
    {DDB_JOIN}
    WHERE p.address = %(address)s
      AND p.time >= %(start)s AND p.time < %(end)s
      AND {PRIVACY_FILTER}
    ORDER BY p.time DESC, p.signal_quality DESC NULLS LAST
    LIMIT %(limit)s
"""


# ARTAS is a structurally different source from aircraft_positions: no device
# database, no privacy opt-out, and its own track boundaries already encoded -
# so no LAG()-based gap detection is needed the way PLAYBACK_SQL needs one for
# OGN's continuous transmitters.
#
# Grouped by track_number, not flight_guid: measured against the loaded
# G-LGCA export, flight_guid is only populated for *part* of a track_number's
# span (ARTAS appears to backfill it once a post-coast reacquisition is
# correlated to the earlier track), so COALESCE(flight_guid, track_number)
# fractures one continuous radar track into extra pieces - verified directly,
# track_number alone gives exactly the contiguous per-coast blocks that
# min/max(time) grouped by track_number shows in the data.
ARTAS_BBOX_PREDICATE = """
    AND (%(west)s::float8 IS NULL OR p.geom && ST_MakeEnvelope(
            %(west)s, %(south)s, %(east)s, %(north)s, 4326)::geography)
"""

ARTAS_PLAYBACK_SQL = f"""
    SELECT DISTINCT ON (track_number, time_bucket(%(resolution)s::interval, time))
           time_bucket(%(resolution)s::interval, time) AS bucket,
           flight_guid, track_number, callsign, ac_id, flight_identifier,
           latitude, longitude, mode_a, mode_c, calculated_height,
           selected_flight_level, ground_speed_kt, calculated_ground_speed_kt,
           track_type, coasting
    FROM artas_positions p
    WHERE time >= %(start)s AND time < %(end)s
      AND latitude IS NOT NULL AND longitude IS NOT NULL
      {ARTAS_BBOX_PREDICATE}
    ORDER BY track_number, bucket, time DESC
    LIMIT %(limit)s
"""


def playback_params(
    start: datetime,
    end: datetime,
    resolution: timedelta,
    gap: timedelta,
    limit: int,
    bbox: tuple[float, float, float, float] | None,
) -> dict[str, Any]:
    west, south, east, north = bbox if bbox else (None, None, None, None)
    return {
        "start": start,
        "end": end,
        "resolution": resolution,
        "gap": gap,
        "limit": limit,
        "west": west,
        "south": south,
        "east": east,
        "north": north,
    }


def artas_playback_params(
    start: datetime,
    end: datetime,
    resolution: timedelta,
    limit: int,
    bbox: tuple[float, float, float, float] | None,
) -> dict[str, Any]:
    west, south, east, north = bbox if bbox else (None, None, None, None)
    return {
        "start": start,
        "end": end,
        "resolution": resolution,
        "limit": limit,
        "west": west,
        "south": south,
        "east": east,
        "north": north,
    }
