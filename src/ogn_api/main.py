"""Read-only HTTP API over the capture database.

The browser never speaks to Postgres. Everything that decides how much data
leaves the database - bucketing, deduplication, privacy filtering, the temporal
identity join - happens here, because at peak the raw feed is far more than a
map can receive.

Connects as a read-only role. Nothing web-facing should hold an account that
can drop a hypertable holding months of capture.
"""

import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from ogn_api import queries
from ogn_utilities.log import configure as configure_logging

log = logging.getLogger("ogn.api")

# Aircraft with no beacon inside this window are not "live" any more. Well
# outside the p90 fix interval of 5s, so an aircraft in a coverage notch does
# not flicker off the map.
LIVE_WINDOW = timedelta(seconds=int(os.environ.get("OGN_LIVE_WINDOW_SECONDS", "120")))

# Ground stations beacon their position every few minutes.
RECEIVER_ONLINE_WINDOW = timedelta(
    minutes=int(os.environ.get("OGN_RECEIVER_ONLINE_MINUTES", "15"))
)

# Gap after which an aircraft's track is treated as a new flight.
FLIGHT_GAP = timedelta(minutes=int(os.environ.get("OGN_FLIGHT_GAP_MINUTES", "10")))

# A backstop, not the primary defence - adaptive resolution is. If a request
# still exceeds this the response says so rather than silently truncating, so a
# caller cannot mistake a clipped track for a real one.
MAX_PLAYBACK_POINTS = int(os.environ.get("OGN_MAX_PLAYBACK_POINTS", "250000"))

MAX_PLAYBACK_SPAN = timedelta(days=int(os.environ.get("OGN_MAX_PLAYBACK_DAYS", "7")))

pool: ConnectionPool | None = None


def connection_string() -> str:
    # Defaults to the read-only role created by migration 005. The password has
    # no default: a missing one must fail loudly at startup rather than fall
    # back to an account with write access.
    user = os.environ.get("OGN_API_DB_USER", "ogn_readonly")
    password = os.environ["OGN_API_DB_PASSWORD"]
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    dbname = os.environ["POSTGRES_DB"]
    return f"host={host} port={port} user={user} password={password} dbname={dbname}"


@asynccontextmanager
async def lifespan(app: FastAPI):
    global pool
    configure_logging()
    pool = ConnectionPool(
        connection_string(),
        min_size=1,
        max_size=int(os.environ.get("OGN_API_POOL_SIZE", "8")),
        kwargs={"row_factory": dict_row},
        open=True,
    )
    log.info("connection pool open")
    try:
        yield
    finally:
        pool.close()
        log.info("connection pool closed")


app = FastAPI(
    title="OGN Tracker API",
    summary="Read-only access to captured Open Glider Network data.",
    lifespan=lifespan,
)
# Tracks are highly repetitive JSON and compress by roughly an order of
# magnitude, which matters most on the playback responses.
#
# compresslevel 5, not Starlette's default of 9: on a multi-megabyte body level 9
# costs several times the CPU of 5 for a few percent smaller output, and that CPU
# is spent on the request path before the first byte leaves.
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)

# Beacons arrive up to ~12h late (see migration 001), so a range that ended
# longer ago than this can no longer change except by a device-database flip.
# Such a response is safe for the browser to reuse; a recent one is not.
SETTLED_AFTER = timedelta(hours=12)
SETTLED_CACHE_SECONDS = 600


def fetch(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    assert pool is not None, "pool not initialised"
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


@app.get("/health")
def health() -> dict[str, Any]:
    """Liveness plus how fresh the data is.

    Reports the newest beacon, so a stalled ingester is visible here rather than
    only as an empty-looking map.
    """
    try:
        row = fetch("SELECT max(received_at) AS latest FROM aircraft_positions", {})[0]
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"database unavailable: {e}") from e

    latest = row["latest"]
    age = (datetime.now(timezone.utc) - latest).total_seconds() if latest else None
    return {
        "status": "ok",
        "latest_beacon": latest,
        "data_age_seconds": round(age) if age is not None else None,
        "ingest_stalled": age is not None and age > 300,
    }


# COVERAGE_DAYS_SQL does a DISTINCT over every position ever captured, and every
# open browser re-asks once a minute. The answer moves slowly, so share it.
AVAILABILITY_TTL_SECONDS = 60
_availability_cache: tuple[float, dict[str, Any]] | None = None


def _set_availability_cache(value: tuple[float, dict[str, Any]]) -> None:
    global _availability_cache
    _availability_cache = value


@app.get("/availability")
def availability() -> dict[str, Any]:
    """Time bounds of the captured history, for constraining a playback picker.

    `days` lists the dates that actually hold positions. The bounds alone are
    not enough to drive a picker: capture has genuine holes inside its own
    span, and offering those dates sends the reader to an empty map with no
    explanation.
    """
    now = time.monotonic()
    cached = _availability_cache
    if cached and now - cached[0] < AVAILABILITY_TTL_SECONDS:
        return cached[1]
    row = fetch(queries.AVAILABILITY_SQL, {})[0]
    days = [r["day"].isoformat() for r in fetch(queries.COVERAGE_DAYS_SQL, {})]
    result = {"earliest": row["earliest"], "latest": row["latest"], "days": days}
    _set_availability_cache((now, result))
    return result


@app.get("/live")
def live() -> dict[str, Any]:
    """Most recent position of every aircraft currently being heard."""
    rows = fetch(queries.LIVE_SQL, {"window": LIVE_WINDOW})
    return {
        "window_seconds": int(LIVE_WINDOW.total_seconds()),
        "count": len(rows),
        "aircraft": rows,
    }


@app.get("/receivers")
def receivers() -> dict[str, Any]:
    """Known ground stations.

    Only stations that have broadcast their own position appear here. A station
    outside the capture area's filter is heard as a receiver_name on aircraft
    beacons but never reports its own location, so its position is unknown -
    roughly half of observed station names, in the measured capture.
    """
    rows = fetch(queries.RECEIVERS_SQL, {"online_window": RECEIVER_ONLINE_WINDOW})
    return {
        "count": len(rows),
        "online": sum(1 for r in rows if r["online"]),
        "receivers": rows,
    }


class PlaybackWindow:
    """Validates and normalises a requested time range."""

    def __init__(
        self,
        start: Annotated[datetime, Query(alias="from", description="ISO 8601, UTC")],
        end: Annotated[datetime, Query(alias="to", description="ISO 8601, UTC")],
    ):
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        if end <= start:
            raise HTTPException(status_code=422, detail="'to' must be after 'from'")
        span = end - start
        if span > MAX_PLAYBACK_SPAN:
            raise HTTPException(
                status_code=422,
                detail=f"range of {span} exceeds the maximum of {MAX_PLAYBACK_SPAN}",
            )
        self.start, self.end, self.span = start, end, span


ARTAS_POINT_FIELDS = (
    "t", "lat", "lon", "mode_a", "mode_c", "calculated_height",
    "selected_flight_level", "ground_speed_kt", "calculated_ground_speed_kt",
    "track_type", "coasting",
)


def _ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment else None


def _round(value: float | None, places: int) -> float | int | None:
    if value is None:
        return None
    return round(value) if places == 0 else round(value, places)


def _playback_response(content: dict[str, Any], window: PlaybackWindow) -> JSONResponse:
    """Serialises directly, bypassing FastAPI's per-value jsonable_encoder pass.

    Returning a dict from a route makes FastAPI walk and re-encode every value
    before json.dumps ever runs - at a few hundred thousand points that walk is
    a large share of the request. The content here is already plain JSON types.
    """
    response = JSONResponse(content)
    if datetime.now(timezone.utc) - window.end > SETTLED_AFTER:
        response.headers["Cache-Control"] = f"private, max-age={SETTLED_CACHE_SECONDS}"
    return response


@app.get("/playback")
def playback(
    window: Annotated[PlaybackWindow, Depends()],
    bbox: Annotated[
        str | None,
        Query(description="west,south,east,north in degrees; omit for everywhere"),
    ] = None,
    resolution_seconds: Annotated[
        int | None,
        Query(ge=1, le=3600, description="override the automatic resolution"),
    ] = None,
) -> Response:
    """Aircraft tracks over a time range, bucketed to keep the response sane.

    Each track's points are columnar - parallel arrays `t` (epoch ms), `lat`,
    `lon`, `alt`, `track`, `speed`, `climb` - rather than one object per point.
    Repeating seven key names and an ISO timestamp on every point was most of
    the payload and most of the browser's parse time. Coordinates are rounded to
    5 decimals (about 1 m), well inside GPS accuracy.
    """
    box = _parse_bbox(bbox)
    resolution = (
        timedelta(seconds=resolution_seconds)
        if resolution_seconds
        else queries.resolution_for(window.span)
    )

    rows = fetch(
        queries.PLAYBACK_SQL,
        queries.playback_params(
            window.start, window.end, resolution, FLIGHT_GAP, MAX_PLAYBACK_POINTS + 1, box
        ),
    )
    truncated = len(rows) > MAX_PLAYBACK_POINTS
    if truncated:
        rows = rows[:MAX_PLAYBACK_POINTS]

    # The actual span of returned rows, distinct from the requested window -
    # lets the frontend trim playback to where data exists instead of idling
    # through empty time. None when the range has no data at all.
    data_from = min((row["bucket"] for row in rows), default=None)
    data_to = max((row["bucket"] for row in rows), default=None)

    tracks: dict[str, dict[str, Any]] = {}
    for row in rows:
        # flight_seq splits an address's points into separate flights, so a
        # gap is a break in the line rather than a leap across the map.
        key = f"{row['address']}:{row['flight_seq']}"
        track = tracks.get(key)
        if track is None:
            track = tracks[key] = {
                "address": row["address"],
                "flight": row["flight_seq"],
                "registration": row["registration"],
                "competition_number": row["competition_number"],
                "aircraft_model": row["aircraft_model"],
                "callsign": row["callsign"],
                "aircraft_type": row["aircraft_type"],
                "beacon_type": row["beacon_type"],
                "source": row["source"],
                "identified": row["identified"],
                "points": {k: [] for k in ("t", "lat", "lon", "alt", "track", "speed", "climb")},
            }
        points = track["points"]
        points["t"].append(_ms(row["bucket"]))
        points["lat"].append(_round(row["latitude"], 5))
        points["lon"].append(_round(row["longitude"], 5))
        points["alt"].append(_round(row["altitude"], 0))
        points["track"].append(row["track"])
        points["speed"].append(_round(row["ground_speed"], 0))
        points["climb"].append(_round(row["climb_rate"], 1))

    return _playback_response(
        {
            "from": _iso(window.start),
            "to": _iso(window.end),
            "data_from": _iso(data_from),
            "data_to": _iso(data_to),
            "resolution_seconds": int(resolution.total_seconds()),
            "flight_gap_minutes": int(FLIGHT_GAP.total_seconds() // 60),
            "bbox": list(box) if box else None,
            "points": len(rows),
            "tracks": list(tracks.values()),
            # Never silently clipped: a caller must be able to tell a truncated
            # track from a real one.
            "truncated": truncated,
        },
        window,
    )


@app.get("/artas/playback")
def artas_playback(
    window: Annotated[PlaybackWindow, Depends()],
    bbox: Annotated[
        str | None,
        Query(description="west,south,east,north in degrees; omit for everywhere"),
    ] = None,
    resolution_seconds: Annotated[
        int | None,
        Query(ge=1, le=3600, description="override the automatic resolution"),
    ] = None,
) -> Response:
    """ARTAS (EUROCONTROL system track) returns over a time range.

    Points are columnar, same as /playback.

    Unlike /playback this is never live - ARTAS is only ever a historical,
    manually-requested export, loaded ahead of time by a separate import tool.
    A range with nothing loaded for it returns an empty tracks list rather than
    an error, so the frontend can distinguish "no ARTAS for this window" from
    a request that failed outright.
    """
    box = _parse_bbox(bbox)
    resolution = (
        timedelta(seconds=resolution_seconds)
        if resolution_seconds
        else queries.resolution_for(window.span)
    )

    rows = fetch(
        queries.ARTAS_PLAYBACK_SQL,
        queries.artas_playback_params(
            window.start, window.end, resolution, MAX_PLAYBACK_POINTS + 1, box
        ),
    )
    truncated = len(rows) > MAX_PLAYBACK_POINTS
    if truncated:
        rows = rows[:MAX_PLAYBACK_POINTS]

    # The actual span of returned rows, distinct from the requested window -
    # lets the frontend trim playback to where data exists instead of idling
    # through empty time. None when the range has no data at all.
    data_from = min((row["bucket"] for row in rows), default=None)
    data_to = max((row["bucket"] for row in rows), default=None)

    tracks: dict[str, dict[str, Any]] = {}
    for row in rows:
        # Grouped by track_number, not flight_guid - see the comment on
        # ARTAS_PLAYBACK_SQL for why: flight_guid only covers part of a
        # track_number's own span in the data this was built against.
        key = str(row["track_number"])
        track = tracks.get(key)
        if track is None:
            track = tracks[key] = {
                "flight_guid": row["flight_guid"],
                "track_number": row["track_number"],
                "callsign": row["callsign"],
                "ac_id": row["ac_id"],
                "flight_identifier": row["flight_identifier"],
                "points": {k: [] for k in ARTAS_POINT_FIELDS},
            }
        points = track["points"]
        points["t"].append(_ms(row["bucket"]))
        points["lat"].append(_round(row["latitude"], 5))
        points["lon"].append(_round(row["longitude"], 5))
        for field in ARTAS_POINT_FIELDS[3:]:
            points[field].append(row[field])

    return _playback_response(
        {
            "from": _iso(window.start),
            "to": _iso(window.end),
            "data_from": _iso(data_from),
            "data_to": _iso(data_to),
            "resolution_seconds": int(resolution.total_seconds()),
            "bbox": list(box) if box else None,
            "points": len(rows),
            "tracks": list(tracks.values()),
            "truncated": truncated,
        },
        window,
    )


@app.get("/aircraft/{address}")
def aircraft(
    address: str,
    hours: Annotated[int, Query(ge=1, le=168)] = 24,
    limit: Annotated[int, Query(ge=1, le=50000)] = 5000,
) -> dict[str, Any]:
    """Recent history for one device, with the identity it held at the time."""
    normalised = address.strip().upper()
    end = datetime.now(timezone.utc)
    rows = fetch(
        queries.AIRCRAFT_SQL,
        {
            "address": normalised,
            "start": end - timedelta(hours=hours),
            "end": end,
            # One over the limit, so hitting it is distinguishable from landing
            # exactly on it.
            "limit": limit + 1,
        },
    )
    if not rows:
        # Also the response when an aircraft has opted out of tracking - the
        # API deliberately does not distinguish "unknown" from "hidden".
        raise HTTPException(status_code=404, detail="no visible positions for this address")

    # Newest first, so the clipped end is the oldest history rather than the
    # current position - a caller drawing a track loses its start, not its head.
    truncated = len(rows) > limit
    if truncated:
        rows = rows[:limit]

    newest = rows[0]
    return {
        "address": normalised,
        "registration": newest["registration"],
        "competition_number": newest["competition_number"],
        "aircraft_model": newest["aircraft_model"],
        "callsign": newest["callsign"],
        "identified": newest["identified"],
        "count": len(rows),
        "positions": rows,
        # Never silently clipped: a caller must be able to tell a truncated
        # track from a real one.
        "truncated": truncated,
    }


def _parse_bbox(raw: str | None) -> tuple[float, float, float, float] | None:
    if not raw:
        return None
    try:
        west, south, east, north = (float(part) for part in raw.split(","))
    except ValueError:
        raise HTTPException(
            status_code=422, detail="bbox must be 'west,south,east,north' in degrees"
        ) from None
    if not (-180 <= west <= 180 and -180 <= east <= 180):
        raise HTTPException(status_code=422, detail="longitude out of range")
    if not (-90 <= south <= 90 and -90 <= north <= 90):
        raise HTTPException(status_code=422, detail="latitude out of range")
    if south >= north:
        raise HTTPException(status_code=422, detail="bbox south must be below north")
    return west, south, east, north
