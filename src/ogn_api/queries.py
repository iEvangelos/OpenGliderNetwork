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
IDENTITY_COLUMNS = """
    CASE WHEN d.identified IS FALSE THEN NULL ELSE d.registration END AS registration,
    CASE WHEN d.identified IS FALSE THEN NULL ELSE d.cn END AS competition_number,
    CASE WHEN d.identified IS FALSE THEN NULL ELSE d.aircraft_model END AS aircraft_model,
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
               dstcall, receiver_name, no_tracking, stealth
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
AVAILABILITY_SQL = """
    SELECT min(time) AS earliest, max(time) AS latest FROM aircraft_positions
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
               no_tracking, stealth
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
