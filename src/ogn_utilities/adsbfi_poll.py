"""Poll adsb.fi's open-data API for ADS-B traffic and write it to aircraft_positions.

OGN relays some ADS-B itself (dstcall OGADSB), but only what its own ground
stations happen to decode on 1090 MHz, which over the default capture area is a
fraction of the traffic. adsb.fi aggregates a much denser receiver network.
Writing its fixes into aircraft_positions rather than a table of their own
means live, playback, the filters and the privacy rules all apply unchanged -
the API only needs to know what to call the source.

Same governing rule as the APRS ingester: nothing the network or the database
does may end the process. A failed poll backs off and tries again; a failed
write drops that poll's batch, counted, and the next poll carries newer fixes
anyway.

adsb.fi asks that its public endpoints be called at most once a second and that
the data be used non-commercially. The interval is floored at one second so a
typo in configuration cannot turn this into a scraper.
"""

import gzip
import json
import logging
import math
import os
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import psycopg

from ogn_utilities.db import connect
from ogn_utilities.log import configure as configure_logging
from ogn_utilities.ogn_live_feed_capture import APRS_FILTER, HEARTBEAT_FILE, Heartbeat

log = logging.getLogger("ogn.adsbfi")

API_BASE = os.environ.get("OGN_ADSBFI_URL", "https://opendata.adsb.fi/api/v2").rstrip("/")
MIN_INTERVAL = 1.0
POLL_INTERVAL = max(MIN_INTERVAL, float(os.environ.get("OGN_ADSBFI_INTERVAL", "5")))
STATS_INTERVAL = float(os.environ.get("OGN_STATS_INTERVAL", "60"))
HTTP_TIMEOUT = 15.0
# No personal or deployment detail in here - it goes to a third party.
USER_AGENT = "ogn-livefeedtracker (+https://www.glidernet.org/)"

# What the API derives the source label from. Distinct from OGN's own OGADSB so
# the two can be compared and filtered separately: the same airliner can arrive
# through both, and which network heard it is exactly what that comparison is
# about.
DSTCALL = "ADSBFI"
RECEIVER_NAME = "adsb.fi"

# readsb keeps an aircraft in its output for up to a minute after the last
# position. Older than this and the "position" is history being repeated.
MAX_POSITION_AGE = 60.0

# adsb.fi caps the radius it will serve.
MAX_RADIUS_NM = 250

# readsb dbFlags bit for LADD - the FAA's "Limiting Aircraft Data Displayed"
# list, an owner's request not to be shown on public displays. Stored, but
# flagged no_tracking so the API's existing privacy filter hides it everywhere,
# the same way an OGN device's no-tracking flag is honoured.
DBFLAG_LADD = 8

FT_TO_M = 0.3048
KT_TO_KMH = 1.852
FPM_TO_MS = 0.00508
EARTH_RADIUS_NM = 3440.065

# ADS-B emitter category -> OGN aircraft type code, so the existing icons, type
# filter and labels work without a second vocabulary. A2 ("small", 15,500-
# 75,000 lb) is regional turboprops and business jets, which OGN files under
# 9 (jet / turboprop) rather than 8 (piston powered).
CATEGORY_TO_OGN_TYPE = {
    "A1": 8,   # light
    "A2": 9,   # small
    "A3": 9,   # large
    "A4": 9,   # high vortex large (B757)
    "A5": 9,   # heavy
    "A6": 9,   # high performance
    "A7": 3,   # rotorcraft
    "B1": 1,   # glider / sailplane
    "B2": 11,  # lighter than air
    "B3": 4,   # parachutist
    "B4": 6,   # ultralight / hang glider / paraglider
    "B6": 13,  # UAV
    "C3": 15,  # point obstacle
    "C4": 15,  # cluster obstacle
    "C5": 15,  # line obstacle
}
# Airside vehicles: tugs, follow-me cars, fire tenders. They transmit, and at a
# major airport there are dozens, but they are not aircraft and drawing them as
# generic arrows would be noise on a traffic map.
SKIP_CATEGORIES = {"C1", "C2"}

INSERT_SQL = """
    INSERT INTO aircraft_positions (
        time, received_at, address, address_type, beacon_type, aircraft_type,
        dstcall, receiver_name,
        latitude, longitude, altitude, track, ground_speed, climb_rate, turn_rate,
        flight_level, no_tracking,
        registration, callsign, icao_type, squawk
    ) VALUES (
        %(time)s, %(received_at)s, %(address)s, %(address_type)s, %(beacon_type)s, %(aircraft_type)s,
        %(dstcall)s, %(receiver_name)s,
        %(latitude)s, %(longitude)s, %(altitude)s, %(track)s, %(ground_speed)s, %(climb_rate)s, %(turn_rate)s,
        %(flight_level)s, %(no_tracking)s,
        %(registration)s, %(callsign)s, %(icao_type)s, %(squawk)s
    )
"""


@dataclass(frozen=True)
class Area:
    """The capture box, shared with the APRS ingester so coverage matches."""

    north: float
    west: float
    south: float
    east: float

    @classmethod
    def from_aprs_filter(cls, spec: str) -> "Area":
        # a/latNorth/lonWest/latSouth/lonEast - the only filter form the
        # ingester is configured with. Anything else is a configuration error
        # worth failing on at startup rather than polling the wrong place.
        parts = spec.strip().split("/")
        if len(parts) != 5 or parts[0] != "a":
            raise ValueError(f"expected an a/N/W/S/E area filter, got {spec!r}")
        north, west, south, east = (float(p) for p in parts[1:])
        if not (south < north and west < east):
            raise ValueError(f"area filter has its edges the wrong way round: {spec!r}")
        return cls(north, west, south, east)

    @property
    def centre(self) -> tuple[float, float]:
        return (self.north + self.south) / 2, (self.west + self.east) / 2

    @property
    def radius_nm(self) -> int:
        """Smallest whole-mile circle around the centre that covers every corner.

        The API only answers circles, so this over-fetches the corners of the
        circle outside the box; contains() trims them.
        """
        lat, lon = self.centre
        farthest = max(
            _distance_nm(lat, lon, corner_lat, corner_lon)
            for corner_lat in (self.north, self.south)
            for corner_lon in (self.west, self.east)
        )
        return min(MAX_RADIUS_NM, math.ceil(farthest) + 1)

    def contains(self, lat: float, lon: float) -> bool:
        return self.south <= lat <= self.north and self.west <= lon <= self.east

    def url(self) -> str:
        lat, lon = self.centre
        return f"{API_BASE}/lat/{lat:.4f}/lon/{lon:.4f}/dist/{self.radius_nm}"


def _distance_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_NM * math.asin(math.sqrt(h))


def _number(value: Any) -> float | None:
    # alt_baro is the string "ground" for aircraft on the ground, and any field
    # can be absent. bool is excluded because it is an int subclass.
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _text(value: Any) -> str | None:
    # flight is space-padded to eight characters by the decoder.
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return None


def build_row(
    aircraft: dict[str, Any], snapshot_time: float, received_at: datetime, area: Area,
    stats: Counter[str],
) -> dict[str, Any] | None:
    """Map one adsb.fi aircraft record onto aircraft_positions, or None to skip."""
    hex_code = aircraft.get("hex")
    if not isinstance(hex_code, str) or not hex_code:
        stats["skipped.no_address"] += 1
        return None
    # '~' marks a non-ICAO address (TIS-B, anonymous). It is not a stable
    # identity and would never join anything, so it is not worth storing.
    if hex_code.startswith("~"):
        stats["skipped.non_icao"] += 1
        return None

    lat, lon = _number(aircraft.get("lat")), _number(aircraft.get("lon"))
    if lat is None or lon is None:
        stats["skipped.no_position"] += 1
        return None
    if not area.contains(lat, lon):
        stats["skipped.outside_area"] += 1
        return None

    category = aircraft.get("category")
    if category in SKIP_CATEGORIES:
        stats["skipped.vehicle"] += 1
        return None

    seen_pos = _number(aircraft.get("seen_pos"))
    if seen_pos is None or seen_pos > MAX_POSITION_AGE:
        stats["skipped.stale"] += 1
        return None
    # The fix's own time is the snapshot time minus its age, rounded to 0.1 s.
    # Rounding is what lets the deduplicator recognise the same fix repeated in
    # the next snapshot: its age grows by exactly the time between snapshots.
    fix_time = round(snapshot_time - seen_pos, 1)

    alt_baro_ft = _number(aircraft.get("alt_baro"))
    alt_geom_ft = _number(aircraft.get("alt_geom"))
    # Geometric first, because OGN's altitudes are GPS altitudes: mixing in
    # barometric figures for an aircraft heard by both networks would make its
    # height step by the QNH difference every time the source alternates.
    alt_ft = alt_geom_ft if alt_geom_ft is not None else alt_baro_ft
    on_ground = aircraft.get("alt_baro") == "ground"

    track = _number(aircraft.get("track"))
    if track is None:
        track = _number(aircraft.get("true_heading"))
    climb_fpm = _number(aircraft.get("geom_rate"))
    if climb_fpm is None:
        climb_fpm = _number(aircraft.get("baro_rate"))
    gs = _number(aircraft.get("gs"))

    db_flags = aircraft.get("dbFlags")
    ladd = isinstance(db_flags, int) and bool(db_flags & DBFLAG_LADD)

    return {
        "time": datetime.fromtimestamp(fix_time, timezone.utc),
        "received_at": received_at,
        # Upper case, the form OGN uses, so an aircraft heard through both
        # networks is one address and /live shows it once.
        "address": hex_code.upper(),
        "address_type": 1,  # ICAO
        # readsb's own source type: adsb_icao, mlat, adsr_icao, tisb_icao, ...
        "beacon_type": _text(aircraft.get("type")),
        "aircraft_type": CATEGORY_TO_OGN_TYPE.get(category, 0),
        "dstcall": DSTCALL,
        "receiver_name": RECEIVER_NAME,
        "latitude": lat,
        "longitude": lon,
        "altitude": None if alt_ft is None else alt_ft * FT_TO_M,
        "track": None if track is None else round(track) % 360,
        "ground_speed": None if gs is None else gs * KT_TO_KMH,
        "climb_rate": 0.0 if on_ground else (None if climb_fpm is None else climb_fpm * FPM_TO_MS),
        "turn_rate": _number(aircraft.get("track_rate")),
        "flight_level": None if alt_baro_ft is None else alt_baro_ft / 100,
        "no_tracking": True if ladd else None,
        "registration": _text(aircraft.get("r")),
        "callsign": _text(aircraft.get("flight")),
        "icao_type": _text(aircraft.get("t")),
        "squawk": _text(aircraft.get("squawk")),
    }


class Deduplicator:
    """Remembers the newest fix time written per address.

    A snapshot repeats an aircraft's last position until a new one is decoded,
    and most aircraft are in every snapshot. Without this, a ground-parked
    aircraft is written every poll for as long as it sits there, and the table
    fills with copies that playback would then have to deduplicate.
    """

    FORGET_AFTER = 600.0

    def __init__(self) -> None:
        self._last: dict[str, datetime] = {}

    def is_new(self, row: dict[str, Any]) -> bool:
        previous = self._last.get(row["address"])
        return previous is None or row["time"] > previous

    def remember(self, rows: list[dict[str, Any]]) -> None:
        for row in rows:
            self._last[row["address"]] = row["time"]

    def prune(self, now: datetime) -> None:
        cutoff = now.timestamp() - self.FORGET_AFTER
        self._last = {a: t for a, t in self._last.items() if t.timestamp() >= cutoff}


def select_rows(
    payload: dict[str, Any], received_at: datetime, area: Area, dedupe: Deduplicator,
    stats: Counter[str],
) -> list[dict[str, Any]]:
    """Every row in a snapshot worth inserting, without yet marking it written."""
    # The snapshot's own clock, not ours: seen_pos is relative to it.
    snapshot_time = _number(payload.get("now")) or received_at.timestamp()
    # v2 calls it "aircraft"; the readsb-compatible v3 shape calls it "ac".
    aircraft = payload.get("aircraft")
    if aircraft is None:
        aircraft = payload.get("ac") or []

    rows = []
    for record in aircraft:
        if not isinstance(record, dict):
            stats["skipped.malformed"] += 1
            continue
        row = build_row(record, snapshot_time, received_at, area, stats)
        if row is None:
            continue
        if not dedupe.is_new(row):
            stats["skipped.unchanged"] += 1
            continue
        rows.append(row)
    stats["aircraft"] += len(aircraft)
    return rows


class RateLimited(Exception):
    def __init__(self, retry_after: float) -> None:
        super().__init__(f"rate limited, retry after {retry_after:.0f}s")
        self.retry_after = retry_after


def fetch(url: str) -> dict[str, Any]:
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip", "Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            body = response.read()
            if response.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
    except urllib.error.HTTPError as e:
        if e.code == 429:
            retry_after = _safe_float(e.headers.get("Retry-After")) or 30.0
            raise RateLimited(retry_after) from e
        raise
    payload = json.loads(body)
    if not isinstance(payload, dict):
        raise ValueError(f"expected a JSON object, got {type(payload).__name__}")
    return payload


def _safe_float(value: str | None) -> float | None:
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


class Writer:
    """One batch per poll, in one transaction: a snapshot lands whole or not at all."""

    def __init__(self) -> None:
        self._conn: psycopg.Connection | None = None

    def connect_now(self) -> None:
        self._conn = connect(autocommit=True)
        log.info("database connection established")

    def write(self, rows: list[dict[str, Any]]) -> None:
        if self._conn is None or self._conn.closed:
            # attempts=1: polling is the retry loop, so do not stall it here.
            self._conn = connect(autocommit=True, attempts=1)
            log.info("database connection established")
        try:
            with self._conn.transaction(), self._conn.cursor() as cursor:
                cursor.executemany(INSERT_SQL, rows)
        except psycopg.OperationalError:
            self.close()
            raise

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None


class Poller:
    FIRST_N_ERRORS = 3
    MAX_BACKOFF = 300.0

    def __init__(self, area: Area, writer: Writer, heartbeat: Heartbeat) -> None:
        self.area = area
        self.url = area.url()
        self.writer = writer
        self.heartbeat = heartbeat
        self.dedupe = Deduplicator()
        self.stats: Counter[str] = Counter()
        self._errors_logged: Counter[str] = Counter()
        self._failures = 0
        self.started = time.monotonic()
        self._last_report = self.started
        self._reported: Counter[str] = Counter()

    def record_error(self, kind: str, exc: BaseException) -> None:
        self.stats[f"error.{kind}"] += 1
        self._errors_logged[kind] += 1
        if self._errors_logged[kind] <= self.FIRST_N_ERRORS:
            log.warning("%s: %s: %s", kind, type(exc).__name__, exc)
            if self._errors_logged[kind] == self.FIRST_N_ERRORS:
                log.warning("further '%s' errors will be counted, not logged", kind)

    def poll_once(self) -> float:
        """One poll. Returns how long to wait before the next one."""
        self.stats["polls"] += 1
        try:
            payload = fetch(self.url)
        except RateLimited as e:
            self.record_error("rate_limited", e)
            return max(e.retry_after, POLL_INTERVAL)
        except Exception as e:
            self.record_error("fetch", e)
            self._failures += 1
            return min(self.MAX_BACKOFF, POLL_INTERVAL * 2 ** self._failures)
        self._failures = 0
        # Liveness is "the feed answered", not "rows were written": a quiet
        # night with nothing new is healthy, and a database outage is not
        # something a restart of this process would fix.
        self.heartbeat.beat()

        received_at = datetime.now(timezone.utc)
        rows = select_rows(payload, received_at, self.area, self.dedupe, self.stats)
        if rows:
            try:
                self.writer.write(rows)
            except Exception as e:
                # Dropped, not retried: the next snapshot carries newer fixes
                # for the same aircraft, and these are not remembered as
                # written so a repeat of them is still accepted.
                self.record_error("database", e)
                self.stats["dropped"] += len(rows)
            else:
                self.dedupe.remember(rows)
                self.stats["inserted"] += len(rows)
        self.dedupe.prune(received_at)
        return POLL_INTERVAL

    def maybe_report(self) -> None:
        now = time.monotonic()
        if now - self._last_report < STATS_INTERVAL:
            return
        delta = {k: self.stats[k] - self._reported[k] for k in ("polls", "aircraft", "inserted")}
        skipped = sum(v for k, v in self.stats.items() if k.startswith("skipped."))
        errors = sum(v for k, v in self.stats.items() if k.startswith("error."))
        log.info(
            "polls=%d aircraft/poll=%.0f inserted=%d (%.1f/s) | totals: rows=%d skipped=%d "
            "dropped=%d errors=%d",
            delta["polls"],
            delta["aircraft"] / delta["polls"] if delta["polls"] else 0,
            delta["inserted"], delta["inserted"] / (now - self._last_report),
            self.stats["inserted"], skipped, self.stats["dropped"], errors,
        )
        self._reported = Counter(self.stats)
        self._last_report = now

    def summary(self) -> str:
        parts = " ".join(f"{k}={v}" for k, v in sorted(self.stats.items()))
        return f"ran {time.monotonic() - self.started:.0f}s | {parts}"

    def run(self) -> None:
        while True:
            started = time.monotonic()
            try:
                wait = self.poll_once()
            except Exception as e:  # pragma: no cover - defensive, must never exit
                self.record_error("handler", e)
                wait = POLL_INTERVAL
            self.maybe_report()
            # Interval measured start to start, so a slow response does not
            # stretch the cadence, but never less than the provider's floor.
            time.sleep(max(MIN_INTERVAL, wait - (time.monotonic() - started)))


def main() -> None:
    configure_logging()
    area = Area.from_aprs_filter(APRS_FILTER)
    writer = Writer()
    # Fail loudly now on a misconfigured database rather than polling into
    # nowhere.
    writer.connect_now()
    poller = Poller(area, writer, Heartbeat(HEARTBEAT_FILE))
    log.info(
        "polling %s every %.0fs (area %s, %d NM radius)",
        poller.url, POLL_INTERVAL, APRS_FILTER, area.radius_nm,
    )
    try:
        poller.run()
    except KeyboardInterrupt:
        log.info("interrupted, shutting down")
    finally:
        log.info("%s", poller.summary())
        writer.close()


if __name__ == "__main__":
    main()
