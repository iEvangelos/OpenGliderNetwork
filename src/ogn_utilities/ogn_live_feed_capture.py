"""Listen to the OGN APRS feed and write position beacons to Postgres.

Designed to run unattended for months. The governing constraint is that nothing
arriving on the socket may end the process: the feed carries malformed packets,
and `AprsClient.run()` only catches socket/OS/Unicode errors, so any other
exception escaping the callback terminates ingestion outright.
"""

import logging
import os
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
from ogn.client import AprsClient
from ogn.parser import parse, AprsParseError

from ogn_utilities.db import connect
from ogn_utilities.log import configure as configure_logging

log = logging.getLogger("ogn.ingest")

Beacon = dict[str, Any]

# APRS-IS only requires a callsign, not real auth, for read-only access.
APRS_USER = os.environ.get("OGN_APRS_USER", "N0CALL")

# Area filter syntax: a/latNorth/lonWest/latSouth/lonEast. The default box runs
# from roughly Coventry down to the south coast of England. Configurable because
# the area of interest is expected to change.
APRS_FILTER = os.environ.get("OGN_APRS_FILTER", "a/52.2/-1.6/50.9/1.4")

# How often to log a summary line. Per-beacon logging at INFO would produce
# ~4.2M lines a day at the measured feed rate, so detail lives at DEBUG.
STATS_INTERVAL = float(os.environ.get("OGN_STATS_INTERVAL", "60"))

# APRS packets carry only HHMMSS, no date. The parser builds the date from
# receipt time and shifts a day if the result lands more than 12h either side of
# it - correct for normal traffic and for midnight rollover, but a beacon delayed
# by more than 12h comes out exactly 24h wrong. That failure always lands in the
# future, so a small forward tolerance catches the whole class. The tolerance
# absorbs ordinary clock jitter between an aircraft's GPS and our host.
FUTURE_TOLERANCE = timedelta(seconds=60)

# Liveness file for a container healthcheck. `restart: unless-stopped` only
# notices a process that has died - it cannot see one that is alive but
# receiving nothing, which is the failure that actually loses data quietly.
# Unset means disabled.
HEARTBEAT_FILE = os.environ.get("OGN_HEARTBEAT_FILE")
HEARTBEAT_INTERVAL = float(os.environ.get("OGN_HEARTBEAT_INTERVAL", "30"))

# Columns line up 1:1 with aircraft_positions in db/migrations/001_initial_schema.sql
# (geom is generated from latitude/longitude and is never inserted directly).
INSERT_POSITION_SQL = """
    INSERT INTO aircraft_positions (
        time, received_at, address, address_type, beacon_type, aircraft_type,
        name, dstcall, receiver_name, relay,
        latitude, longitude, altitude, track, ground_speed, climb_rate, turn_rate,
        flight_level, signal_quality, signal_power, error_count, frequency_offset,
        gps_quality, symboltable, symbolcode, no_tracking, stealth, real_address,
        software_version, hardware_version, user_comment, raw_message,
        wind_direction, wind_speed, wind_speed_peak, temperature, rainfall_1h,
        rainfall_24h, humidity, barometric_pressure
    ) VALUES (
        %(time)s, %(received_at)s, %(address)s, %(address_type)s, %(beacon_type)s, %(aircraft_type)s,
        %(name)s, %(dstcall)s, %(receiver_name)s, %(relay)s,
        %(latitude)s, %(longitude)s, %(altitude)s, %(track)s, %(ground_speed)s, %(climb_rate)s, %(turn_rate)s,
        %(flight_level)s, %(signal_quality)s, %(signal_power)s, %(error_count)s, %(frequency_offset)s,
        %(gps_quality)s, %(symboltable)s, %(symbolcode)s, %(no_tracking)s, %(stealth)s, %(real_address)s,
        %(software_version)s, %(hardware_version)s, %(user_comment)s, %(raw_message)s,
        %(wind_direction)s, %(wind_speed)s, %(wind_speed_peak)s, %(temperature)s, %(rainfall_1h)s,
        %(rainfall_24h)s, %(humidity)s, %(barometric_pressure)s
    )
"""

# beacon_type='receiver' position beacons report a ground station's own location.
# last_seen tracks RECEIPT time, not beacon time: stations replay cached beacons
# (one was measured 3h14m stale), so beacon time would report a live station as
# silent for hours. The WHERE guard stops an out-of-order beacon moving a
# station's recorded state backwards.
UPSERT_RECEIVER_SQL = """
    INSERT INTO receivers (name, latitude, longitude, altitude, first_seen, last_seen)
    VALUES (%(name)s, %(latitude)s, %(longitude)s, %(altitude)s, %(seen_at)s, %(seen_at)s)
    ON CONFLICT (name) DO UPDATE SET
        latitude = EXCLUDED.latitude,
        longitude = EXCLUDED.longitude,
        altitude = EXCLUDED.altitude,
        last_seen = EXCLUDED.last_seen
    WHERE EXCLUDED.last_seen > receivers.last_seen
"""


def format_status(beacon: Beacon) -> str:
    """Receiver status beacon, for DEBUG logging. Not persisted."""
    return (
        f"status {beacon.get('name', '?')} v{beacon.get('version', '?')} "
        f"{beacon.get('platform', '?')} "
        f"CPU={beacon.get('cpu_load', 0.0):.2f} "
        f"RAM={beacon.get('free_ram', 0)}/{beacon.get('total_ram', 0)}MB "
        f"temp={beacon.get('cpu_temp', 0.0):.1f}C "
        f"NTP={beacon.get('ntp_error', 0.0):.2f}s "
        f"noise={beacon.get('rec_input_noise', 0.0):.2f}dB "
        f"visible={beacon.get('senders_visible', 0)}/{beacon.get('senders_total', 0)} "
        # latency is not cast to a number by the parser - it arrives as a string
        # like '2.1', so it must not be formatted as a float.
        f"latency={beacon.get('latency', '?')}"
    )


def format_position(beacon: Beacon) -> str:
    """Position beacon, for DEBUG logging."""
    return (
        f"{beacon.get('name', '?')} ({beacon.get('beacon_type', '?')}) "
        f"lat={beacon.get('latitude', 0.0):.5f} lon={beacon.get('longitude', 0.0):.5f} "
        f"alt={beacon.get('altitude', 0.0):.1f}m track={beacon.get('track', 0)} "
        f"speed={beacon.get('ground_speed', 0.0):.2f}km/h "
        f"climb={beacon.get('climb_rate', 0.0):.2f}m/s "
        f"via={beacon.get('receiver_name', '?')}"
    )


def format_weather(beacon: Beacon) -> str:
    """Weather-station readings carried on a position_weather beacon."""
    return (
        f"  weather: wind={beacon.get('wind_direction', 0)}deg "
        f"{beacon.get('wind_speed', 0.0):.1f}km/h "
        f"(gust {beacon.get('wind_speed_peak', 0.0):.1f}km/h) "
        f"temp={beacon.get('temperature', 0.0):.1f}C "
        # humidity is a fraction 0-1, so %-formatting is correct here
        f"humidity={beacon.get('humidity', 0.0):.0%} "
        # barometric_pressure is TENTHS of hPa: 10201 = 1020.1 hPa
        f"pressure={(beacon.get('barometric_pressure') or 0) / 10:.1f}hPa"
    )


class Heartbeat:
    """Touches a file while position beacons are arriving.

    Deliberately keyed on beacon *receipt*, not on successful database writes.
    Those are different failures: if the database is down the ingester is still
    doing its job and the circuit breaker is handling it, and conflating the two
    would make a healthcheck restart a process whose feed is perfectly healthy.

    Rate-limited, because at the measured feed rate an untimed touch would be
    ~50 filesystem writes a second to say something that changes once a minute.
    """

    def __init__(self, path: str | None, interval: float = HEARTBEAT_INTERVAL) -> None:
        self.path = Path(path) if path else None
        self.interval = interval
        # None, not 0.0: time.monotonic()'s zero is the boot (on macOS, the last
        # wake), so a 0.0 sentinel reads as "beaten at boot" and swallows every
        # beat for the first `interval` seconds of uptime - exactly when the
        # first beacon arrives, and exactly when a healthcheck starts looking.
        self._last: float | None = None
        self._warned = False

    def beat(self) -> None:
        if self.path is None:
            return
        now = time.monotonic()
        if self._last is not None and now - self._last < self.interval:
            return
        self._last = now
        try:
            self.path.touch()
        except OSError as e:
            # A heartbeat that cannot be written is a monitoring problem, not a
            # reason to stop capturing. Warn once, then stay quiet.
            if not self._warned:
                log.warning("could not write heartbeat to %s: %s", self.path, e)
                self._warned = True


class IngestStats:
    """Counters summarised to the log every STATS_INTERVAL seconds.

    Also rate-limits error logging: the first few of each distinct failure get a
    full message, everything after that is only counted. A malformed-packet storm
    must not turn into a log storm.
    """

    FIRST_N_ERRORS = 3

    def __init__(self, heartbeat: "Heartbeat | None" = None) -> None:
        self.heartbeat = heartbeat or Heartbeat(None)
        self.counts: Counter[str] = Counter()
        self.errors_seen: Counter[str] = Counter()
        self.started = time.monotonic()
        self._last_report = self.started
        self._prev_received = 0
        self._prev_inserted = 0

    def bump(self, key: str, n: int = 1) -> None:
        self.counts[key] += n

    def record_error(self, kind: str, exc: BaseException, context: str = "") -> None:
        self.counts[f"error.{kind}"] += 1
        # Also break down by exception type. "942 parse errors" does not say how
        # many were the bare ValueError that used to end the process versus the
        # AprsParseError the old code already handled - and that difference is
        # the whole argument for the wider except.
        self.counts[f"error.{kind}.{type(exc).__name__}"] += 1
        self.errors_seen[kind] += 1
        if self.errors_seen[kind] <= self.FIRST_N_ERRORS:
            log.warning(
                "%s: %s: %s%s", kind, type(exc).__name__, exc,
                f" | {context[:200]}" if context else "",
            )
            if self.errors_seen[kind] == self.FIRST_N_ERRORS:
                log.warning("further '%s' errors will be counted, not logged", kind)

    def maybe_report(self) -> None:
        now = time.monotonic()
        if now - self._last_report < STATS_INTERVAL:
            return
        window = now - self._last_report
        received = self.counts["received"] - self._prev_received
        inserted = self.counts["inserted"] - self._prev_inserted
        log.info(
            "recv=%d (%.1f/s) inserted=%d | totals: rows=%d receivers=%d "
            "parse_err=%d db_err=%d dropped=%d clamped=%d | up %s",
            received, received / window, inserted,
            self.counts["inserted"],
            self.counts["receiver_upsert"],
            self.counts["error.parse"],
            self.counts["error.database"],
            self.counts["dropped_db_unavailable"],
            self.counts["clamped_future_time"],
            _duration(now - self.started),
        )
        self._prev_received = self.counts["received"]
        self._prev_inserted = self.counts["inserted"]
        self._last_report = now

    def summary(self) -> str:
        elapsed = time.monotonic() - self.started
        rate = self.counts["received"] / elapsed if elapsed else 0
        breakdown = ", ".join(
            f"{key.split('.', 2)[-1]}={count}"
            for key, count in sorted(self.counts.items())
            if key.count(".") == 2 and key.startswith("error.")
        )
        return (
            f"ran {_duration(elapsed)} | received={self.counts['received']} "
            f"({rate:.1f}/s) inserted={self.counts['inserted']} "
            f"keepalives={self.counts['keepalive']} "
            f"parse_err={self.counts['error.parse']} "
            f"db_err={self.counts['error.database']} "
            f"handler_err={self.counts['error.handler']} "
            f"dropped={self.counts['dropped_db_unavailable']} "
            f"clamped={self.counts['clamped_future_time']}"
            + (f" | by type: {breakdown}" if breakdown else "")
        )


def _duration(seconds: float) -> str:
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m{s:02d}s"


class BeaconWriter:
    """Owns the database connection and reconnects when it drops.

    A Postgres restart, or the network blipping between the ingester and the
    database, must not end a months-long run.

    Recovery deliberately never blocks the caller. Beacons arrive at ~49/s and
    the socket reader is single-threaded, so stalling here to retry a connection
    backs up the TCP receive buffer and gets us disconnected by APRS-IS - losing
    far more data than the outage itself. Instead the writer opens a circuit for
    DB_CIRCUIT_SECONDS, drops beacons (counted) while it is open, and probes
    again afterwards.
    """

    DB_CIRCUIT_SECONDS = 5.0

    def __init__(self, stats: IngestStats) -> None:
        self.stats = stats
        self._conn: psycopg.Connection | None = None
        self._circuit_open_until = 0.0

    def _connection(self) -> psycopg.Connection:
        if self._conn is None or self._conn.closed:
            # attempts=1: fail fast and let the circuit breaker do the waiting,
            # rather than backing off inline while the feed queues up.
            self._conn = connect(autocommit=True, attempts=1)
            log.info("database connection established")
        return self._conn

    def connect_now(self) -> None:
        """Open the connection eagerly so startup misconfiguration fails loudly."""
        self._conn = connect(autocommit=True)
        log.info("database connection established")

    def write(self, beacon: Beacon) -> None:
        if time.monotonic() < self._circuit_open_until:
            self.stats.bump("dropped_db_unavailable")
            return

        params = build_position_params(beacon, self.stats)
        try:
            self._execute(params, beacon)
        except psycopg.OperationalError:
            # Connection-level failure. Try once on a fresh connection, since the
            # common case is a single stale socket rather than a real outage.
            self._discard()
            try:
                self._execute(params, beacon)
            except Exception as retry_error:
                self.stats.record_error("database", retry_error, beacon.get("raw_message", ""))
                self._discard()
                self._circuit_open_until = time.monotonic() + self.DB_CIRCUIT_SECONDS
                log.warning(
                    "database unavailable, dropping beacons for %.0fs",
                    self.DB_CIRCUIT_SECONDS,
                )
        except psycopg.Error as e:
            # A statement-level problem (bad value, constraint). The connection is
            # fine and the next beacon will very likely succeed, so just count it.
            self.stats.record_error("database", e, beacon.get("raw_message", ""))

    def _execute(self, params: dict[str, Any], beacon: Beacon) -> None:
        with self._connection().cursor() as cursor:
            cursor.execute(INSERT_POSITION_SQL, params)
            self.stats.bump("inserted")
            if beacon.get("beacon_type") == "receiver":
                cursor.execute(
                    UPSERT_RECEIVER_SQL,
                    {
                        "name": beacon.get("name"),
                        "latitude": beacon.get("latitude"),
                        "longitude": beacon.get("longitude"),
                        "altitude": beacon.get("altitude"),
                        "seen_at": params["received_at"],
                    },
                )
                self.stats.bump("receiver_upsert")

    def _discard(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def close(self) -> None:
        self._discard()


def build_position_params(beacon: Beacon, stats: IngestStats) -> dict[str, Any]:
    """Map a parsed beacon onto aircraft_positions columns."""
    received_at: datetime | None = beacon.get("reference_timestamp")
    # "time" is NOT NULL; fall back to receipt time if the packet had no HHMMSS.
    moment: datetime | None = beacon.get("timestamp") or received_at

    if moment and received_at and moment > received_at + FUTURE_TOLERANCE:
        # Only reachable via the parser's >12h date-shift failure. Clamping keeps
        # the position (bounded and honest) rather than discarding it.
        stats.bump("clamped_future_time")
        moment = received_at

    return {
        "time": moment,
        "received_at": received_at,
        # NULL for ground station and weather beacons, which report their own
        # position and have no device address. The callsign is already carried
        # in `name`; copying it here would put non-hex values in a column the
        # device database joins against, and give every station its own
        # compression segment. See migration 004.
        "address": beacon.get("address"),
        "address_type": beacon.get("address_type"),
        "beacon_type": beacon.get("beacon_type"),
        "aircraft_type": beacon.get("aircraft_type"),
        "name": beacon.get("name"),
        "dstcall": beacon.get("dstcall"),
        "receiver_name": beacon.get("receiver_name"),
        "relay": beacon.get("relay"),
        "latitude": beacon.get("latitude"),
        "longitude": beacon.get("longitude"),
        "altitude": beacon.get("altitude"),
        "track": beacon.get("track"),
        "ground_speed": beacon.get("ground_speed"),
        "climb_rate": beacon.get("climb_rate"),
        "turn_rate": beacon.get("turn_rate"),
        # the parser's key is "flightlevel", no underscore, and it is a string
        "flight_level": beacon.get("flightlevel"),
        "signal_quality": beacon.get("signal_quality"),
        "signal_power": beacon.get("signal_power"),
        "error_count": beacon.get("error_count"),
        "frequency_offset": beacon.get("frequency_offset"),
        "gps_quality": beacon.get("gps_quality"),
        "symboltable": beacon.get("symboltable"),
        "symbolcode": beacon.get("symbolcode"),
        # the parser's key is "no-tracking", with a hyphen
        "no_tracking": beacon.get("no-tracking"),
        "stealth": beacon.get("stealth"),
        "real_address": beacon.get("real_address"),
        "software_version": beacon.get("software_version"),
        "hardware_version": beacon.get("hardware_version"),
        "user_comment": beacon.get("user_comment"),
        "raw_message": beacon.get("raw_message"),
        "wind_direction": beacon.get("wind_direction"),
        "wind_speed": beacon.get("wind_speed"),
        "wind_speed_peak": beacon.get("wind_speed_peak"),
        "temperature": beacon.get("temperature"),
        "rainfall_1h": beacon.get("rainfall_1h"),
        "rainfall_24h": beacon.get("rainfall_24h"),
        "humidity": beacon.get("humidity"),
        "barometric_pressure": beacon.get("barometric_pressure"),
    }


def handle_beacon(raw_message: str, writer: BeaconWriter) -> None:
    """Parse one line and persist it if it is a position report."""
    stats = writer.stats
    stats.bump("received")
    stats.maybe_report()

    # Server banners and keepalives start with '#'. We deliberately do not parse
    # them: doing so makes the parser adopt the server's clock as the reference
    # for every subsequent packet's date, which then depends on banners
    # continuing to arrive. The local clock is the more predictable anchor.
    if raw_message.startswith("#"):
        stats.bump("keepalive")
        log.debug("server: %s", raw_message)
        return

    try:
        beacon: Beacon = parse(raw_message)
    except AprsParseError as e:
        stats.record_error("parse", e, raw_message)
        return
    except (ValueError, KeyError, IndexError, TypeError) as e:
        # parse() raises bare ValueError on some malformed packets (an APRS
        # packet with an empty payload, for one) - not AprsParseError. Uncaught,
        # that ends ingestion.
        stats.record_error("parse", e, raw_message)
        return

    aprs_type = beacon.get("aprs_type")

    if aprs_type in ("position", "position_weather"):
        # Feed liveness is measured here, on receipt, before any database work.
        stats.heartbeat.beat()
        if log.isEnabledFor(logging.DEBUG):
            log.debug("%s", format_position(beacon))
            if aprs_type == "position_weather":
                log.debug("%s", format_weather(beacon))
        writer.write(beacon)
    elif aprs_type == "status":
        stats.bump("status")
        if log.isEnabledFor(logging.DEBUG):
            log.debug("%s", format_status(beacon))
    else:
        stats.bump(f"skipped.{aprs_type}")


def process_beacon(raw_message: str, writer: BeaconWriter) -> None:
    """Callback for AprsClient.run(). Must never raise.

    AprsClient.run() catches only socket, OS and Unicode errors, so anything else
    escaping here would unwind out of run() and end the process.
    """
    try:
        handle_beacon(raw_message, writer)
    except Exception as e:
        writer.stats.record_error("handler", e, raw_message)


def main() -> None:
    configure_logging()

    stats = IngestStats(Heartbeat(HEARTBEAT_FILE))
    writer = BeaconWriter(stats)

    # Fail loudly now if the database is unreachable or misconfigured, rather
    # than connecting to APRS-IS and silently dropping everything we receive.
    writer.connect_now()

    client = AprsClient(aprs_user=APRS_USER, aprs_filter=APRS_FILTER)
    if HEARTBEAT_FILE:
        log.info("heartbeat file: %s (every %.0fs)", HEARTBEAT_FILE, HEARTBEAT_INTERVAL)
    log.info("connecting to APRS-IS as %s with filter %r", APRS_USER, APRS_FILTER)
    client.connect()

    # connect() logs and sets a kill flag on failure rather than raising, so
    # run() would return immediately and the process would exit 0 as though it
    # had succeeded. sock_file only exists after a successful connect.
    if not hasattr(client, "sock_file"):
        log.critical("could not connect to APRS-IS")
        raise SystemExit(1)

    try:
        # run() blocks, calling process_beacon() for each line. Extra kwargs are
        # forwarded straight through to the callback. autoreconnect keeps the
        # APRS socket alive; the database side is handled by BeaconWriter.
        client.run(callback=process_beacon, autoreconnect=True, writer=writer)
        log.warning("APRS client stopped receiving")
    except KeyboardInterrupt:
        log.info("interrupted, shutting down")
    finally:
        log.info("%s", stats.summary())
        client.disconnect()
        writer.close()


if __name__ == "__main__":
    main()
