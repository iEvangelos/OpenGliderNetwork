"""Tests for the read-only API.

The rules worth protecting here are the ones whose failure is silent: an
opted-out aircraft appearing on the map, a playback response quietly truncated,
or identity resolved from current state instead of the state at the time.
"""

import os
from datetime import datetime, timedelta, timezone

import pytest

from ogn_api import queries


# --------------------------------------------------------------------------
# Resolution ladder - pure, no database
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "span,expected_seconds",
    [
        (timedelta(minutes=5), 1),
        (timedelta(minutes=15), 1),
        (timedelta(minutes=16), 5),
        (timedelta(hours=1), 5),
        (timedelta(hours=2), 15),
        (timedelta(hours=6), 15),
        (timedelta(hours=12), 60),
        (timedelta(days=1), 60),
        (timedelta(days=3), 300),
    ],
)
def test_resolution_coarsens_with_range(span, expected_seconds):
    """A peak hour holds ~189k distinct fixes.

    Unbucketed that is roughly 19 MB of JSON for one hour, and millions of
    points for twelve. The server picks resolution so the payload stays bounded
    however long a range the caller asks for.
    """
    assert queries.resolution_for(span).total_seconds() == expected_seconds


def test_longer_ranges_never_return_finer_buckets():
    previous = 0
    for hours in (0.1, 0.5, 2, 5, 12, 30, 100):
        seconds = queries.resolution_for(timedelta(hours=hours)).total_seconds()
        assert seconds >= previous, f"{hours}h got finer buckets than a shorter range"
        previous = seconds


# --------------------------------------------------------------------------
# Query construction
# --------------------------------------------------------------------------

def test_every_position_query_filters_privacy():
    """Beacon flags and the device opt-out must apply to all three endpoints."""
    for sql in (queries.LIVE_SQL, queries.PLAYBACK_SQL, queries.AIRCRAFT_SQL):
        assert "no_tracking IS NOT TRUE" in sql
        assert "stealth IS NOT TRUE" in sql
        assert "d.tracked IS NOT FALSE" in sql


def test_identity_is_nulled_not_dropped_when_unidentified():
    """An unidentified aircraft is still tracked and drawn, just anonymous."""
    assert "d.identified IS FALSE THEN NULL" in queries.IDENTITY_COLUMNS


def test_device_join_is_temporal():
    """Joining to current state would rewrite history when an aircraft is sold."""
    joined = " ".join(queries.DDB_JOIN.split())
    assert "p.time >= d.valid_from" in joined
    assert "d.valid_to IS NULL OR p.time < d.valid_to" in joined


def test_every_position_query_exposes_a_transmission_source():
    """beacon_type cannot distinguish ADS-B.

    The parser maps OGADSB, OGADSL and plain APRS all to "unknown", so an
    ADS-B filter is impossible without deriving the source from dstcall.
    """
    for sql in (queries.LIVE_SQL, queries.PLAYBACK_SQL, queries.AIRCRAFT_SQL):
        assert "AS source" in sql
    assert "'OGADSB'  THEN 'ADS-B'" in queries.SOURCE_EXPR
    assert "'OGFLR'   THEN 'FLARM'" in queries.SOURCE_EXPR
    # Anything unmapped must still be a usable filter option, not NULL.
    assert "ELSE 'Other'" in queries.SOURCE_EXPR


def test_aircraft_type_prefers_the_registry_over_the_beacon():
    """Devices transmit 0, 10 or 14 for a mix of gliders, Cessnas and helicopters.

    Those codes are unknown or unallocated in the OGN specification and nothing
    can be inferred from them, so the registry's classification wins where there
    is one. This drives both the type filter and which icon is drawn.
    """
    for sql in (queries.LIVE_SQL, queries.PLAYBACK_SQL, queries.AIRCRAFT_SQL):
        assert "AS aircraft_type" in sql
    resolved = " ".join(queries.RESOLVED_AIRCRAFT_TYPE.split())
    assert "d.aircraft_type NOT IN (0, 10, 14)" in resolved
    assert "ELSE p.aircraft_type" in resolved, "must fall back to the beacon"


def test_playback_deduplicates_preferring_strongest_signal():
    """1.5 receivers hear the average fix; undeduplicated they stack and jitter."""
    assert "DISTINCT ON (address, time_bucket" in queries.PLAYBACK_SQL
    assert "signal_quality DESC NULLS LAST" in queries.PLAYBACK_SQL


def test_single_aircraft_history_deduplicates():
    """Duplicates cost track length, not just bytes.

    The rows are LIMITed, so with duplication measured up to 3.55x on this
    capture an undeduplicated query spends most of its budget redrawing points
    it already has and the track stops short of where the flight began.
    """
    assert "DISTINCT ON (p.time)" in queries.AIRCRAFT_SQL
    assert "signal_quality DESC NULLS LAST" in queries.AIRCRAFT_SQL


# --------------------------------------------------------------------------
# Live endpoint against real data
# --------------------------------------------------------------------------

@pytest.fixture(scope="module")
def client():
    """A TestClient, skipping when the read-only role is not reachable.

    The API deliberately has no fallback to the owner account, so a missing
    password is a skip rather than a silent connection with write access.
    """
    if "OGN_API_DB_PASSWORD" not in os.environ:
        pytest.skip("OGN_API_DB_PASSWORD not set")
    from fastapi.testclient import TestClient

    from ogn_api.main import app

    try:
        with TestClient(app) as test_client:
            test_client.get("/health").raise_for_status()
            yield test_client
    except Exception as e:  # pragma: no cover - environment dependent
        pytest.skip(f"API not reachable: {type(e).__name__}: {e}")


def test_health_reports_data_freshness(client):
    body = client.get("/health").json()
    assert body["status"] == "ok"
    # Surfaces a stalled ingester here rather than only as an empty map.
    assert "ingest_stalled" in body


def test_live_returns_one_row_per_aircraft(client):
    body = client.get("/live").json()
    addresses = [a["address"] for a in body["aircraft"]]
    assert len(addresses) == len(set(addresses)), "an aircraft appeared twice"
    assert body["count"] == len(addresses)


def test_live_reports_a_source_for_every_aircraft(client):
    body = client.get("/live").json()
    if not body["aircraft"]:
        pytest.skip("nothing currently airborne")
    for a in body["aircraft"]:
        assert a["source"], f"{a['address']} has no source"


def test_source_carries_information_beacon_type_does_not(client):
    """The whole reason source exists.

    The parser collapses OGADSB, OGADSL and plain APRS into beacon_type
    'unknown', so filtering on beacon_type cannot separate ADS-B from anything
    else that landed in the same bucket. This asserts the derived source
    actually splits that bucket rather than mirroring it.
    """
    aircraft = client.get("/live").json()["aircraft"]
    unknown = [a for a in aircraft if a["beacon_type"] == "unknown"]
    if not unknown:
        pytest.skip("nothing with beacon_type 'unknown' currently airborne")

    sources = {a["source"] for a in unknown}
    assert "unknown" not in sources, "source must not just echo beacon_type"
    assert sources <= {"ADS-B", "ADS-L", "APRS", "Other"}, (
        f"beacon_type 'unknown' resolved to unexpected sources: {sources}"
    )
    # Every one of them must have been given a concrete label; 'Other' is the
    # catch-all and would mean the dstcall mapping has a gap.
    unmapped = [a["address"] for a in unknown if a["source"] == "Other"]
    assert not unmapped, f"dstcall mapping has a gap for: {unmapped[:5]}"


def test_registry_rescues_a_useless_beacon_type(client):
    """End-to-end version of the resolution rule, against real captured data.

    Finds an aircraft whose device transmitted an uninformative type code but
    which the registry classifies properly, and asserts the API reports the
    registry's answer. Without this the glider icon never appears for the
    several models that transmit code 14.
    """
    import psycopg

    from ogn_utilities.db import connect

    try:
        with connect(autocommit=True, attempts=1) as conn:
            row = conn.execute("""
                SELECT DISTINCT ON (p.address)
                       p.address, p.aircraft_type AS beacon_code,
                       d.aircraft_type AS registry_code
                FROM aircraft_positions p
                JOIN ddb_device_versions d
                  ON d.device_id = p.address AND d.valid_to IS NULL
                WHERE p.time > now() - interval '2 minutes'
                  AND p.address IS NOT NULL
                  AND p.aircraft_type IN (0, 10, 14)
                  AND d.aircraft_type NOT IN (0, 10, 14)
                ORDER BY p.address, p.time DESC
                LIMIT 1
            """).fetchone()
    except psycopg.Error as e:  # pragma: no cover
        pytest.skip(f"database unavailable: {e}")
    if not row:
        pytest.skip("no aircraft currently needs the registry to rescue its type")

    address, beacon_code, registry_code = row
    reported = {a["address"]: a for a in client.get("/live").json()["aircraft"]}
    if address not in reported:
        pytest.skip(f"{address} no longer live")
    assert reported[address]["aircraft_type"] == registry_code
    assert reported[address]["aircraft_type"] != beacon_code


def test_opted_out_aircraft_are_hidden_everywhere(client):
    """The strongest test available: a device the registry says not to track.

    Verified against real captured data, where such an aircraft exists with
    over a hundred stored positions.
    """
    import psycopg

    from ogn_utilities.db import connect

    try:
        with connect(autocommit=True, attempts=1) as conn:
            row = conn.execute("""
                SELECT DISTINCT p.address FROM aircraft_positions p
                JOIN ddb_device_versions d
                  ON d.device_id = p.address AND d.valid_to IS NULL
                WHERE d.tracked IS FALSE LIMIT 1
            """).fetchone()
    except psycopg.Error as e:  # pragma: no cover
        pytest.skip(f"database unavailable: {e}")
    if not row:
        pytest.skip("no opted-out aircraft in the captured data")

    opted_out = row[0]
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=2)
    playback = client.get(
        "/playback",
        params={"from": start.isoformat(), "to": end.isoformat()},
    ).json()

    assert playback["tracks"], "no tracks at all - the filter proves nothing"
    assert opted_out not in {t["address"] for t in playback["tracks"]}
    assert opted_out not in {a["address"] for a in client.get("/live").json()["aircraft"]}
    assert client.get(f"/aircraft/{opted_out}").status_code == 404


def test_playback_reports_its_own_resolution(client):
    end = datetime.now(timezone.utc)
    body = client.get(
        "/playback",
        params={"from": (end - timedelta(hours=4)).isoformat(), "to": end.isoformat()},
    ).json()
    assert body["resolution_seconds"] == 15
    # Truncation must always be visible, never silent.
    assert body["truncated"] is False


def test_playback_points_stay_inside_the_requested_window(client):
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=2)
    body = client.get(
        "/playback", params={"from": start.isoformat(), "to": end.isoformat()}
    ).json()
    for track in body["tracks"]:
        for ms in track["points"]["t"]:
            moment = datetime.fromtimestamp(ms / 1000, timezone.utc)
            assert start - timedelta(seconds=60) <= moment <= end


def test_bbox_narrows_the_result(client):
    end = datetime.now(timezone.utc)
    params = {"from": (end - timedelta(hours=3)).isoformat(), "to": end.isoformat()}
    wide = client.get("/playback", params=params).json()
    narrow = client.get("/playback", params={**params, "bbox": "-1.0,51.0,-0.5,51.5"}).json()
    assert narrow["points"] <= wide["points"]
    assert narrow["bbox"] == [-1.0, 51.0, -0.5, 51.5]


def test_flight_segmentation_splits_on_a_gap(client):
    """One aircraft may hold several tracks; each must be one continuous flight."""
    end = datetime.now(timezone.utc)
    body = client.get(
        "/playback",
        params={"from": (end - timedelta(hours=20)).isoformat(), "to": end.isoformat()},
    ).json()
    gap = timedelta(minutes=body["flight_gap_minutes"])
    for track in body["tracks"]:
        times = [datetime.fromtimestamp(ms / 1000, timezone.utc) for ms in track["points"]["t"]]
        for earlier, later in zip(times, times[1:]):
            assert later - earlier <= gap, (
                f"{track['address']} has a {later - earlier} hole inside one flight"
            )


# --------------------------------------------------------------------------
# Single-aircraft history
# --------------------------------------------------------------------------

def test_history_holds_one_position_per_instant(client):
    """The map draws this as a line, so a repeated fix is a doubled-back vertex."""
    live = client.get("/live").json()["aircraft"]
    if not live:
        pytest.skip("nothing airborne right now")

    for aircraft in live[:5]:
        body = client.get(f"/aircraft/{aircraft['address']}", params={"hours": 6}).json()
        times = [p["time"] for p in body["positions"]]
        assert len(times) == len(set(times)), f"{aircraft['address']} repeats a fix"
        # Newest first, so a truncated response keeps the head of the track.
        assert times == sorted(times, reverse=True)


def test_history_truncation_is_reported(client):
    """A clipped track must not be mistakeable for a short flight."""
    live = client.get("/live").json()["aircraft"]
    if not live:
        pytest.skip("nothing airborne right now")

    address = live[0]["address"]
    whole = client.get(f"/aircraft/{address}", params={"hours": 6, "limit": 50000}).json()
    assert whole["truncated"] is False
    if whole["count"] < 2:
        pytest.skip(f"{address} has only just appeared")

    clipped = client.get(f"/aircraft/{address}", params={"hours": 6, "limit": 1}).json()
    assert clipped["count"] == 1
    assert clipped["truncated"] is True
    # The kept end is the newest, so a truncated track still reaches the aircraft.
    assert clipped["positions"][0]["time"] == whole["positions"][0]["time"]


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "params,reason",
    [
        ({"from": "2026-08-12T10:00:00", "to": "2026-08-12T09:00:00"}, "to before from"),
        ({"from": "2026-08-01T00:00:00", "to": "2026-08-12T00:00:00"}, "range too long"),
        ({"from": "2026-08-12T09:00:00", "to": "2026-08-12T10:00:00", "bbox": "1,2,3"}, "short bbox"),
        ({"from": "2026-08-12T09:00:00", "to": "2026-08-12T10:00:00", "bbox": "1,60,2,50"}, "inverted bbox"),
        ({"from": "2026-08-12T09:00:00", "to": "2026-08-12T10:00:00", "bbox": "1,2,3,200"}, "latitude out of range"),
    ],
)
def test_bad_requests_are_rejected(client, params, reason):
    assert client.get("/playback", params=params).status_code == 422, reason


def test_unknown_aircraft_is_404(client):
    assert client.get("/aircraft/ZZZZZZ").status_code == 404
