"""Tests for the adsb.fi poller.

The failures worth guarding against are the quiet ones: units left in feet and
knots (an airliner drawn at 3x its height), the same parked aircraft written
every poll for hours, a LADD-listed aircraft shown publicly, or a failed write
silently marking fixes as stored.
"""

from collections import Counter
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from ogn_api import queries
from ogn_utilities import adsbfi_poll as poll
from ogn_utilities.adsbfi_poll import Area, Deduplicator, build_row, select_rows

AREA = Area.from_aprs_filter("a/52.2/-1.6/50.9/1.4")
NOW = 1_795_808_020.0
RECEIVED = datetime.fromtimestamp(NOW + 0.3, timezone.utc)


def aircraft(**overrides):
    record = {
        "hex": "4080ad", "type": "adsb_icao", "flight": "EZY647N ", "r": "G-UZLY",
        "t": "A20N", "category": "A3", "alt_baro": 18225, "alt_geom": 18500,
        "gs": 355.0, "track": 348.63, "track_rate": 0.09, "baro_rate": 3200,
        "geom_rate": 3150, "squawk": "4220", "lat": 51.64, "lon": -0.77,
        "seen_pos": 0.5,
    }
    record.update(overrides)
    return {k: v for k, v in record.items() if v is not None}


def row(**overrides):
    return build_row(aircraft(**overrides), NOW, RECEIVED, AREA, Counter())


# --------------------------------------------------------------------------
# Area
# --------------------------------------------------------------------------

def test_area_matches_the_ingester_filter():
    assert (AREA.north, AREA.west, AREA.south, AREA.east) == (52.2, -1.6, 50.9, 1.4)
    assert AREA.centre == pytest.approx((51.55, -0.1))


def test_radius_covers_every_corner_of_the_box():
    lat, lon = AREA.centre
    for corner in ((52.2, -1.6), (52.2, 1.4), (50.9, -1.6), (50.9, 1.4)):
        assert poll._distance_nm(lat, lon, *corner) <= AREA.radius_nm
    # ...without wildly over-fetching: the box's half-diagonal is ~67 NM.
    assert AREA.radius_nm < 80


def test_url_is_a_radius_query_around_the_centre():
    assert AREA.url().endswith(f"/lat/51.5500/lon/-0.1000/dist/{AREA.radius_nm}")


@pytest.mark.parametrize("spec", ["r/51/0/100", "a/50/-1/52/1", "a/52/1/50", "nonsense"])
def test_unusable_area_filters_fail_at_startup(spec):
    with pytest.raises(ValueError):
        Area.from_aprs_filter(spec)


# --------------------------------------------------------------------------
# Mapping one aircraft
# --------------------------------------------------------------------------

def test_units_are_converted_to_the_ogn_ones():
    r = row()
    assert r["altitude"] == pytest.approx(18500 * 0.3048)       # ft -> m
    assert r["ground_speed"] == pytest.approx(355 * 1.852)      # kt -> km/h
    assert r["climb_rate"] == pytest.approx(3150 * 0.00508)     # ft/min -> m/s
    assert r["flight_level"] == pytest.approx(182.25)


def test_geometric_altitude_is_preferred_to_barometric():
    """OGN altitudes are GPS altitudes; mixing in pressure altitude would make
    an aircraft heard by both networks step by the QNH difference."""
    assert row()["altitude"] == pytest.approx(18500 * 0.3048)
    assert row(alt_geom=None)["altitude"] == pytest.approx(18225 * 0.3048)


def test_aircraft_on_the_ground_is_kept_with_no_climb():
    r = row(alt_baro="ground", alt_geom=None, baro_rate=None, geom_rate=None)
    assert r is not None
    assert r["altitude"] is None
    assert r["flight_level"] is None
    assert r["climb_rate"] == 0.0


def test_identity_is_carried_and_normalised():
    r = row()
    assert r["address"] == "4080AD", "must match OGN's upper-case form to join and dedupe"
    assert r["address_type"] == 1
    assert r["callsign"] == "EZY647N", "decoder pads to eight characters"
    assert (r["registration"], r["icao_type"], r["squawk"]) == ("G-UZLY", "A20N", "4220")
    assert r["dstcall"] == poll.DSTCALL
    assert r["beacon_type"] == "adsb_icao"


def test_fix_time_is_snapshot_time_minus_position_age():
    r = row(seen_pos=4.2)
    assert r["time"].timestamp() == pytest.approx(NOW - 4.2, abs=0.06)
    assert r["received_at"] == RECEIVED


def test_track_falls_back_to_heading_and_wraps():
    assert row(track=359.7)["track"] == 0
    assert row(track=None, true_heading=91.4)["track"] == 91


@pytest.mark.parametrize(
    "category,expected",
    [("A1", 8), ("A2", 9), ("A3", 9), ("A5", 9), ("A7", 3), ("B1", 1), ("B6", 13), ("A0", 0), (None, 0)],
)
def test_emitter_category_maps_to_ogn_type(category, expected):
    assert row(category=category)["aircraft_type"] == expected


@pytest.mark.parametrize(
    "overrides,reason",
    [
        ({"hex": "~2a1b3c"}, "skipped.non_icao"),
        ({"lat": None}, "skipped.no_position"),
        ({"lat": 53.5}, "skipped.outside_area"),
        ({"lon": 2.0}, "skipped.outside_area"),
        ({"category": "C1"}, "skipped.vehicle"),
        ({"category": "C2"}, "skipped.vehicle"),
        ({"seen_pos": 75.0}, "skipped.stale"),
        ({"seen_pos": None}, "skipped.stale"),
    ],
)
def test_records_not_worth_storing_are_skipped_and_counted(overrides, reason):
    stats = Counter()
    assert build_row(aircraft(**overrides), NOW, RECEIVED, AREA, stats) is None
    assert stats[reason] == 1


def test_ladd_aircraft_are_stored_but_flagged_hidden():
    """The API's privacy filter already drops no_tracking rows everywhere."""
    assert row(dbFlags=8)["no_tracking"] is True
    assert row(dbFlags=1)["no_tracking"] is None  # military: shown
    assert row()["no_tracking"] is None


# --------------------------------------------------------------------------
# Snapshots and deduplication
# --------------------------------------------------------------------------

def snapshot(now, *records):
    return {"now": now, "aircraft": list(records)}


def test_a_repeated_fix_is_written_once():
    """readsb repeats a position until a new one is decoded; a parked aircraft
    would otherwise be written every poll for as long as it sits there."""
    dedupe, stats = Deduplicator(), Counter()
    first = select_rows(snapshot(NOW, aircraft(seen_pos=1.0)), RECEIVED, AREA, dedupe, stats)
    assert len(first) == 1
    dedupe.remember(first)

    # Five seconds later, same fix: its age has grown by exactly five seconds.
    later = RECEIVED + timedelta(seconds=5)
    again = select_rows(snapshot(NOW + 5, aircraft(seen_pos=6.0)), later, AREA, dedupe, stats)
    assert again == []
    assert stats["skipped.unchanged"] == 1

    moved = select_rows(snapshot(NOW + 5, aircraft(seen_pos=0.2, lat=51.66)), later, AREA, dedupe, stats)
    assert len(moved) == 1


def test_both_response_shapes_are_read():
    dedupe = Deduplicator()
    assert len(select_rows({"now": NOW, "ac": [aircraft()]}, RECEIVED, AREA, dedupe, Counter())) == 1


def test_malformed_entries_do_not_break_a_snapshot():
    stats = Counter()
    rows = select_rows(snapshot(NOW, "junk", aircraft()), RECEIVED, AREA, Deduplicator(), stats)
    assert len(rows) == 1
    assert stats["skipped.malformed"] == 1


# --------------------------------------------------------------------------
# Poll loop
# --------------------------------------------------------------------------

class FakeWriter:
    def __init__(self, fail=False):
        self.fail = fail
        self.batches = []

    def write(self, rows):
        if self.fail:
            raise psycopg.OperationalError("database went away")
        self.batches.append(rows)


class FakeHeartbeat:
    def __init__(self):
        self.beats = 0

    def beat(self):
        self.beats += 1


def make_poller(monkeypatch, payload_or_exc, writer):
    def fake_fetch(url):
        if isinstance(payload_or_exc, Exception):
            raise payload_or_exc
        return payload_or_exc

    monkeypatch.setattr(poll, "fetch", fake_fetch)
    return poll.Poller(AREA, writer, FakeHeartbeat())


def test_a_failed_write_is_dropped_and_not_remembered(monkeypatch):
    """Otherwise the next poll would treat the lost fixes as already stored."""
    payload = {"now": datetime.now(timezone.utc).timestamp(), "aircraft": [aircraft()]}
    poller = make_poller(monkeypatch, payload, FakeWriter(fail=True))
    poller.poll_once()
    assert poller.stats["dropped"] == 1
    assert poller.stats["error.database"] == 1

    poller.writer = FakeWriter()
    poller.poll_once()
    assert poller.stats["inserted"] == 1, "the same fix must still be accepted after a failure"


def test_heartbeat_tracks_the_feed_not_the_database(monkeypatch):
    payload = {"now": datetime.now(timezone.utc).timestamp(), "aircraft": [aircraft()]}
    poller = make_poller(monkeypatch, payload, FakeWriter(fail=True))
    poller.poll_once()
    assert poller.heartbeat.beats == 1


def test_fetch_failures_back_off_and_do_not_beat(monkeypatch):
    poller = make_poller(monkeypatch, OSError("network down"), FakeWriter())
    waits = [poller.poll_once() for _ in range(3)]
    assert waits == sorted(waits) and waits[0] > poll.POLL_INTERVAL
    assert all(w <= poller.MAX_BACKOFF for w in waits)
    assert poller.heartbeat.beats == 0


def test_rate_limiting_waits_as_long_as_asked(monkeypatch):
    poller = make_poller(monkeypatch, poll.RateLimited(42.0), FakeWriter())
    assert poller.poll_once() == 42.0


# --------------------------------------------------------------------------
# API side
# --------------------------------------------------------------------------

def test_api_labels_the_source():
    assert f"'{poll.DSTCALL}'  THEN 'adsb.fi'" in queries.SOURCE_EXPR


def test_registry_identity_wins_over_the_transmitted_one():
    assert "COALESCE(d.registration, p.registration)" in queries.IDENTITY_COLUMNS
    for sql in (queries.LIVE_SQL, queries.PLAYBACK_SQL):
        assert "registration, callsign, icao_type, squawk" in sql, "CTE must carry the columns"


# --------------------------------------------------------------------------
# Against the real schema
# --------------------------------------------------------------------------

class _Rollback(Exception):
    pass


def test_rows_insert_against_the_real_schema(db_conn):
    """Catches a column the module writes that migration 008 did not add."""
    r = row()
    with pytest.raises(_Rollback):
        with db_conn.transaction(), db_conn.cursor() as cursor:
            try:
                cursor.execute(poll.INSERT_SQL, r)
            except psycopg.errors.UndefinedColumn as e:
                pytest.fail(f"schema is missing a column - run ogn-migrate? {e}")
            cursor.execute(
                "SELECT registration, callsign FROM aircraft_positions "
                "WHERE address = %s AND time = %s AND dstcall = %s",
                (r["address"], r["time"], poll.DSTCALL),
            )
            assert cursor.fetchone() == ("G-UZLY", "EZY647N")
            raise _Rollback
