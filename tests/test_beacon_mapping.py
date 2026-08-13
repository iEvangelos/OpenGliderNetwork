"""Pin the parser-to-column mapping and the ingester's crash resilience.

The mapping is easy to get subtly wrong: several parser keys do not match their
column names ("flightlevel", "no-tracking"), and several fields arrive as a type
that differs from the column's ("flightlevel" is a string, "software_version" a
float). None of that was covered before.
"""

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from ogn.parser import parse

from ogn_utilities.ogn_live_feed_capture import (
    INSERT_POSITION_SQL,
    BeaconWriter,
    IngestStats,
    build_position_params,
    handle_beacon,
    process_beacon,
)

MIGRATION = Path(__file__).resolve().parents[1] / "db" / "migrations" / "001_initial_schema.sql"


def params_for(raw: str) -> dict:
    return build_position_params(parse(raw), IngestStats())


# --------------------------------------------------------------------------
# Field mapping
# --------------------------------------------------------------------------

def test_flightlevel_maps_to_flight_level(raw_beacons):
    """Parser key is 'flightlevel'; the column is flight_level."""
    params = params_for(raw_beacons["adsb_flightlevel"])
    assert params["flight_level"] is not None
    # It arrives as a string and reaches a double precision column; psycopg sends
    # str with the unknown OID so Postgres coerces it. Pin the type so a future
    # parser change that breaks the coercion is caught here.
    assert isinstance(params["flight_level"], str)


def test_no_tracking_hyphenated_key_maps(raw_beacons):
    """Parser key is 'no-tracking', with a hyphen; the column is no_tracking."""
    params = params_for(raw_beacons["flarm_basic"])
    assert params["no_tracking"] is False
    assert params["stealth"] is False


def test_version_fields_reach_text_columns(raw_beacons):
    """software_version is a float and hardware_version an int, both into text."""
    params = params_for(raw_beacons["flarm_full"])
    assert isinstance(params["software_version"], float)
    assert isinstance(params["hardware_version"], int)
    assert params["real_address"] is not None


def test_weather_beacon_maps_every_weather_field(raw_beacons):
    params = params_for(raw_beacons["weather_station"])
    assert params["wind_direction"] == 175
    assert params["temperature"] == pytest.approx(15.0)
    # humidity is a fraction, not a percentage
    assert 0.0 <= params["humidity"] <= 1.0
    assert params["humidity"] == pytest.approx(0.93)
    # barometric_pressure is tenths of hPa: 10201 == 1020.1 hPa
    assert params["barometric_pressure"] == 10201


@pytest.mark.parametrize("label", ["receiver", "weather_station"])
def test_station_beacons_have_no_device_address(raw_beacons, label):
    """Stations report their own position and carry no device address.

    Copying the callsign into `address` put non-hex values into the column the
    device database joins against, and gave every station its own compression
    segment. The callsign is already in `name`.
    """
    beacon = parse(raw_beacons[label])
    assert "address" not in beacon
    params = build_position_params(beacon, IngestStats())
    assert params["address"] is None
    assert params["name"] == beacon["name"]


def test_aircraft_addresses_are_always_hex(full_capture):
    """Whatever lands in `address` must be a device id, never a callsign."""
    stats = IngestStats()
    seen = 0
    for raw in full_capture:
        if raw.startswith("#"):
            continue
        beacon = parse(raw)
        if not beacon.get("aprs_type", "").startswith("position"):
            continue
        params = build_position_params(beacon, stats)
        # time is NOT NULL and must survive every real beacon.
        assert params["time"] is not None, raw
        if params["address"] is not None:
            assert re.fullmatch(r"[0-9A-F]{6}", params["address"]), raw
            assert params["address"] != params["name"], raw
            seen += 1
    assert seen > 0


def test_insert_column_list_matches_the_migration():
    """Guards against schema and INSERT drifting apart."""
    insert_cols = {
        c.strip()
        for c in re.search(r"aircraft_positions \((.*?)\) VALUES", INSERT_POSITION_SQL, re.S)
        .group(1).replace("\n", " ").split(",")
        if c.strip()
    }
    table = re.search(
        r"CREATE TABLE IF NOT EXISTS aircraft_positions \((.*?)\n\);",
        MIGRATION.read_text(), re.S,
    ).group(1)
    schema_cols = {
        m.group(1)
        for line in table.split("\n")
        if (m := re.match(r"^\s{4}([a-z_0-9]+)\s{2,}", line.split("--")[0]))
    }
    # geom is generated from latitude/longitude and must never be inserted.
    assert schema_cols - insert_cols == {"geom"}
    assert insert_cols - schema_cols == set()


# --------------------------------------------------------------------------
# Timestamp handling
# --------------------------------------------------------------------------

def test_future_timestamp_is_clamped_to_receipt_time():
    """A beacon delayed >12h comes back from the parser exactly 24h forward.

    createTimestamp derives the date from receipt time and shifts a day when the
    result lands more than 12h either side. Beyond that window it picks the wrong
    day, and the error always lands in the future.
    """
    received = datetime(2026, 8, 11, 9, 0, 0, tzinfo=timezone.utc)
    beacon = {
        "timestamp": received + timedelta(hours=11),  # implausible: 11h ahead
        "reference_timestamp": received,
        "address": "DDDD77",
        "name": "FLRDDDD77",
    }
    stats = IngestStats()
    params = build_position_params(beacon, stats)
    assert params["time"] == received
    assert stats.counts["clamped_future_time"] == 1


def test_small_forward_skew_is_left_alone():
    """Ordinary clock jitter between aircraft GPS and our host must not clamp."""
    received = datetime(2026, 8, 11, 9, 0, 0, tzinfo=timezone.utc)
    ahead = received + timedelta(seconds=5)
    stats = IngestStats()
    params = build_position_params(
        {"timestamp": ahead, "reference_timestamp": received, "address": "DDDD77"}, stats
    )
    assert params["time"] == ahead
    assert stats.counts["clamped_future_time"] == 0


def test_missing_packet_timestamp_falls_back_to_receipt():
    received = datetime(2026, 8, 11, 9, 0, 0, tzinfo=timezone.utc)
    params = build_position_params(
        {"reference_timestamp": received, "address": "DDDD77"}, IngestStats()
    )
    assert params["time"] == received


# --------------------------------------------------------------------------
# Crash resilience
# --------------------------------------------------------------------------

class ExplodingWriter(BeaconWriter):
    """Stands in for a database that fails on every write."""

    def __init__(self):
        super().__init__(IngestStats())

    def write(self, beacon):
        raise RuntimeError("database on fire")


@pytest.mark.parametrize(
    "label", ["malformed_empty_payload", "malformed_garbage", "server_banner"]
)
def test_malformed_input_does_not_escape_the_handler(raw_beacons, label):
    """AprsClient.run() only catches socket/OS/Unicode errors.

    Anything else escaping the callback unwinds out of run() and ends ingestion.
    'malformed_empty_payload' raises a bare ValueError from parse() - not
    AprsParseError - which is what killed the previous version.
    """
    writer = BeaconWriter(IngestStats())
    process_beacon(raw_beacons[label], writer)  # must not raise
    assert writer.stats.counts["received"] == 1


def test_empty_payload_raises_valueerror_from_parse_directly(raw_beacons):
    """Pins the underlying behaviour the handler defends against."""
    with pytest.raises(ValueError):
        parse(raw_beacons["malformed_empty_payload"])


def test_writer_failure_does_not_escape_the_handler(raw_beacons):
    writer = ExplodingWriter()
    process_beacon(raw_beacons["flarm_basic"], writer)  # must not raise
    assert writer.stats.counts["error.handler"] == 1


def test_every_real_beacon_survives_the_handler(full_capture):
    """Replay the whole capture. Nothing may raise, and positions must persist."""
    writer = BeaconWriter(IngestStats())
    written = []
    writer.write = written.append
    for raw in full_capture:
        process_beacon(raw, writer)
    stats = writer.stats
    assert stats.counts["received"] == len(full_capture)
    assert stats.counts["error.handler"] == 0
    assert stats.counts["error.parse"] == 0
    assert len(written) > 0


def test_handler_counts_unparseable_lines_without_raising(raw_beacons):
    writer = BeaconWriter(IngestStats())
    handle_beacon(raw_beacons["malformed_garbage"], writer)
    assert writer.stats.counts["error.parse"] == 1


@pytest.mark.parametrize("label", ["malformed_empty_payload", "malformed_garbage"])
def test_parse_failures_handled_at_the_parse_layer_not_by_the_safety_net(
    raw_beacons, label
):
    """Calls handle_beacon directly, with no catch-all underneath it.

    process_beacon's `except Exception` would mask a too-narrow except around
    parse(), so asserting "did not raise" through process_beacon proves nothing.
    Going straight at handle_beacon removes the net, and classifying the failure
    as error.parse rather than error.handler proves it was handled deliberately.
    """
    writer = BeaconWriter(IngestStats())
    handle_beacon(raw_beacons[label], writer)  # must not raise
    assert writer.stats.counts["error.parse"] == 1
    assert writer.stats.counts["error.handler"] == 0


# --------------------------------------------------------------------------
# Receiver upsert
# --------------------------------------------------------------------------

class RecordingCursor:
    def __init__(self, calls):
        self.calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.calls.append((sql, params))


class RecordingConnection:
    closed = False

    def __init__(self):
        self.calls = []

    def cursor(self):
        return RecordingCursor(self.calls)


# Receipt time for the replayed fixtures, an hour or so after the APRS clock they
# carry. Left to itself parse() dates a packet's HHMMSS against "now", so before
# 10:50 UTC the receiver fixture's 105025h arrives from the future, gets clamped
# to receipt time, and the beacon-time/receipt-time distinction this section is
# about disappears. Pinning the reference makes the two unambiguously different.
# use_server_timestamp=False matters: with it on, parse() overwrites the
# reference with the server clock (or "now") and ignores what it was passed.
RECEIVED_AT = datetime(2026, 8, 11, 12, 0, 0, tzinfo=timezone.utc)


def write_capturing_sql(raw: str) -> list[tuple[str, dict]]:
    writer = BeaconWriter(IngestStats())
    writer._conn = RecordingConnection()
    writer.write(parse(raw, reference_timestamp=RECEIVED_AT, use_server_timestamp=False))
    return writer._conn.calls


def test_receiver_last_seen_uses_receipt_time_not_beacon_time(raw_beacons):
    """Stations replay cached beacons - one was measured 3h14m stale.

    Keying liveness off the beacon's own clock reports a station that was heard
    seconds ago as silent for hours.
    """
    calls = write_capturing_sql(raw_beacons["receiver"])
    upserts = [params for sql, params in calls if "INSERT INTO receivers" in sql]
    assert len(upserts) == 1
    positions = [params for sql, params in calls if "INTO aircraft_positions" in sql]
    # The fixture is a station heard at RECEIVED_AT replaying a beacon its own
    # clock stamped 105025h, 1h09m earlier.
    assert positions[0]["time"] == RECEIVED_AT - timedelta(hours=1, minutes=9, seconds=35)
    assert upserts[0]["seen_at"] == RECEIVED_AT == positions[0]["received_at"]
    # And specifically NOT the beacon's own timestamp, which is what was wrong.
    assert upserts[0]["seen_at"] != positions[0]["time"]


def test_non_receiver_beacons_do_not_touch_the_receivers_table(raw_beacons):
    calls = write_capturing_sql(raw_beacons["flarm_basic"])
    assert not [sql for sql, _ in calls if "INSERT INTO receivers" in sql]


def test_receiver_upsert_refuses_to_move_state_backwards():
    """An out-of-order beacon must not rewind a station's recorded position."""
    from ogn_utilities.ogn_live_feed_capture import UPSERT_RECEIVER_SQL

    normalised = " ".join(UPSERT_RECEIVER_SQL.split())
    assert "WHERE EXCLUDED.last_seen > receivers.last_seen" in normalised


# --------------------------------------------------------------------------
# Log volume
# --------------------------------------------------------------------------

def test_summary_breaks_errors_down_by_exception_type(raw_beacons):
    """"942 parse errors" doesn't say how many would have killed the old code.

    AprsParseError was already handled; a bare ValueError was not. The breakdown
    is what tells those apart in a 24-hour run.
    """
    writer = BeaconWriter(IngestStats())
    handle_beacon(raw_beacons["malformed_empty_payload"], writer)   # ValueError
    handle_beacon(raw_beacons["malformed_garbage"], writer)         # AprsParseError

    counts = writer.stats.counts
    assert counts["error.parse"] == 2
    assert counts["error.parse.ValueError"] == 1
    assert counts["error.parse.AprsParseError"] == 1

    summary = writer.stats.summary()
    assert "parse_err=2" in summary
    assert "by type:" in summary
    assert "ValueError=1" in summary
    assert "AprsParseError=1" in summary


def test_summary_omits_the_breakdown_when_there_are_no_errors():
    assert "by type:" not in IngestStats().summary()


def test_periodic_summary_not_per_beacon(caplog, raw_beacons):
    """At ~49 beacons/s, per-beacon INFO logging is ~4.2M lines a day."""
    import logging

    writer = BeaconWriter(IngestStats())
    writer.write = lambda beacon: None
    with caplog.at_level(logging.INFO, logger="ogn.ingest"):
        for _ in range(500):
            process_beacon(raw_beacons["flarm_basic"], writer)
    assert len(caplog.records) == 0
