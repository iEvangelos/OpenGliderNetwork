"""Tests for the temporal device-database sync.

The property under test throughout: a position recorded at time T must resolve to
the identity that was correct at T, not the identity that is correct now. That is
the whole reason this table is versioned rather than overwritten.
"""

from datetime import datetime, timedelta, timezone

import pytest

from ogn_utilities import ogn_device_db_capture as ddb


def device(device_id="DDDD77", **overrides):
    base = {
        "device_id": device_id,
        "device_type": "F",
        "aircraft_model": "Duo Discus t",
        "registration": "G-JIFI",
        "cn": "620",
        "tracked": "Y",
        "identified": "Y",
        "aircraft_type": 1,
    }
    return {**base, **overrides}


# --------------------------------------------------------------------------
# Normalisation
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw,expected",
    [("Y", True), ("N", False), ("y", True), (True, True), (None, None), ("", None)],
)
def test_yn_strings_become_booleans(raw, expected):
    """The DDB serves 'Y'/'N' where the column is boolean."""
    assert ddb.as_bool(raw) is expected


def test_device_id_is_uppercased():
    """Addresses from the parser are uppercase hex; the join needs both sides to match."""
    assert ddb.normalise(device(device_id="dddd77"))["device_id"] == "DDDD77"


def test_blank_strings_become_null():
    row = ddb.normalise(device(registration="", cn="   "))
    assert row["registration"] is None
    assert row["cn"] is None


def test_unparseable_aircraft_type_is_null_not_an_error():
    assert ddb.normalise(device(aircraft_type="not a number"))["aircraft_type"] is None


def test_device_without_an_id_is_dropped():
    assert ddb.normalise(device(device_id="")) is None


# --------------------------------------------------------------------------
# Change detection
# --------------------------------------------------------------------------

def test_identical_devices_hash_identically():
    assert ddb.normalise(device())["content_hash"] == ddb.normalise(device())["content_hash"]


def test_changing_any_identity_field_changes_the_hash():
    baseline = ddb.normalise(device())["content_hash"]
    for field, value in [
        ("registration", "G-OTHER"), ("cn", "999"), ("aircraft_model", "ASK-21"),
        ("tracked", "N"), ("identified", "N"), ("aircraft_type", 2), ("device_type", "O"),
    ]:
        assert ddb.normalise(device(**{field: value}))["content_hash"] != baseline, field


def test_field_values_cannot_shift_across_the_separator():
    """('AB', None) and (None, 'AB') must not collide.

    A naive join on an empty separator would hash both to the same string.
    """
    a = ddb.normalise(device(registration="AB", cn=None))["content_hash"]
    b = ddb.normalise(device(registration=None, cn="AB"))["content_hash"]
    assert a != b


# --------------------------------------------------------------------------
# Sync behaviour (needs a database)
# --------------------------------------------------------------------------

@pytest.fixture
def clean_ddb(db_conn):
    """Isolate each test, restoring whatever was there afterwards."""
    db_conn.execute("CREATE TEMP TABLE ddb_backup AS SELECT * FROM ddb_device_versions")
    db_conn.execute("DELETE FROM ddb_device_versions")
    try:
        yield db_conn
    finally:
        db_conn.execute("DELETE FROM ddb_device_versions")
        db_conn.execute("INSERT INTO ddb_device_versions SELECT * FROM ddb_backup")
        db_conn.execute("DROP TABLE ddb_backup")


def versions(conn, device_id="DDDD77"):
    return conn.execute(
        "SELECT registration, valid_from, valid_to FROM ddb_device_versions "
        "WHERE device_id = %s ORDER BY valid_from",
        (device_id,),
    ).fetchall()


def test_first_import_backdates_to_infinity(clean_ddb):
    """Positions captured before device tracking began must still resolve."""
    ddb.sync(clean_ddb, [device()], datetime.now(timezone.utc))
    (registration, valid_from, valid_to), = versions(clean_ddb)
    assert registration == "G-JIFI"
    assert valid_from == datetime.min.replace(tzinfo=timezone.utc)
    assert valid_to is None


def test_unchanged_device_does_not_create_a_new_version(clean_ddb):
    now = datetime.now(timezone.utc)
    ddb.sync(clean_ddb, [device()], now)
    stats = ddb.sync(clean_ddb, [device()], now + timedelta(days=1))
    assert len(versions(clean_ddb)) == 1
    assert stats["versions_opened"] == 0
    assert stats["unchanged"] == 1


def test_changed_device_closes_the_old_version_and_opens_a_new_one(clean_ddb):
    """John sells to Grace: both eras must remain queryable."""
    day_one = datetime(2026, 8, 11, tzinfo=timezone.utc)
    day_two = datetime(2026, 8, 12, tzinfo=timezone.utc)
    ddb.sync(clean_ddb, [device(registration="G-JIFI")], day_one)
    ddb.sync(clean_ddb, [device(registration="G-GRACE")], day_two)

    rows = versions(clean_ddb)
    assert len(rows) == 2
    assert rows[0][0] == "G-JIFI" and rows[0][2] == day_two      # closed at day two
    assert rows[1][0] == "G-GRACE" and rows[1][2] is None        # current


def test_temporal_join_resolves_to_the_identity_of_the_time(clean_ddb):
    """The property the whole design exists for."""
    day_one = datetime(2026, 8, 11, tzinfo=timezone.utc)
    day_two = datetime(2026, 8, 12, tzinfo=timezone.utc)
    ddb.sync(clean_ddb, [device(registration="G-JIFI")], day_one)
    ddb.sync(clean_ddb, [device(registration="G-GRACE")], day_two)

    def registration_at(moment):
        return clean_ddb.execute("""
            SELECT registration FROM ddb_device_versions
            WHERE device_id = 'DDDD77'
              AND %s >= valid_from AND (valid_to IS NULL OR %s < valid_to)
        """, (moment, moment)).fetchone()[0]

    assert registration_at(day_one + timedelta(hours=6)) == "G-JIFI"
    assert registration_at(day_two + timedelta(hours=6)) == "G-GRACE"
    # A position from before tracking began still resolves, thanks to -infinity.
    assert registration_at(datetime(2020, 1, 1, tzinfo=timezone.utc)) == "G-JIFI"


def test_vanished_device_is_closed_but_not_reopened(clean_ddb):
    day_one = datetime(2026, 8, 11, tzinfo=timezone.utc)
    day_two = datetime(2026, 8, 12, tzinfo=timezone.utc)
    ddb.sync(clean_ddb, [device("DDDD77"), device("AAAAAA")], day_one)
    ddb.sync(clean_ddb, [device("DDDD77")], day_two)

    gone = versions(clean_ddb, "AAAAAA")
    assert len(gone) == 1 and gone[0][2] == day_two
    assert versions(clean_ddb, "DDDD77")[0][2] is None


def test_at_most_one_open_version_per_device(clean_ddb):
    """The invariant the sync's close-then-open sequence depends on."""
    now = datetime.now(timezone.utc)
    for day, registration in enumerate(["A", "B", "C", "D"]):
        ddb.sync(clean_ddb, [device(registration=registration)], now + timedelta(days=day))
    open_count = clean_ddb.execute(
        "SELECT count(*) FROM ddb_device_versions WHERE device_id='DDDD77' AND valid_to IS NULL"
    ).fetchone()[0]
    assert open_count == 1
    assert len(versions(clean_ddb)) == 4


def test_suspiciously_small_snapshot_is_refused(clean_ddb):
    """A truncated download must not retire most of the fleet."""
    now = datetime.now(timezone.utc)
    ddb.sync(clean_ddb, [device(f"{i:06X}") for i in range(100)], now)
    with pytest.raises(ValueError, match="refusing to close"):
        ddb.sync(clean_ddb, [device("000000")], now + timedelta(days=1))
    # Nothing was closed.
    still_open = clean_ddb.execute(
        "SELECT count(*) FROM ddb_device_versions WHERE valid_to IS NULL"
    ).fetchone()[0]
    assert still_open == 100


def test_force_overrides_the_shrink_guard(clean_ddb):
    now = datetime.now(timezone.utc)
    ddb.sync(clean_ddb, [device(f"{i:06X}") for i in range(100)], now)
    stats = ddb.sync(clean_ddb, [device("000000")], now + timedelta(days=1), min_ratio=0.0)
    assert stats["versions_closed"] == 99


def test_duplicate_device_ids_in_one_snapshot_do_not_break_the_invariant(clean_ddb):
    now = datetime.now(timezone.utc)
    ddb.sync(
        clean_ddb,
        [device(registration="FIRST"), device(registration="SECOND")],
        now,
    )
    rows = versions(clean_ddb)
    assert len(rows) == 1
    assert rows[0][0] == "SECOND"  # last statement about a device wins


def test_empty_snapshot_is_rejected(clean_ddb):
    with pytest.raises(ValueError, match="no usable devices"):
        ddb.sync(clean_ddb, [], datetime.now(timezone.utc))
