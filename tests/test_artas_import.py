"""Pin the ARTAS CSV import: area filtering, value cleanup, and the two
guards that make re-running safe.

The cleanup rules are the easy part to get subtly wrong, because the export
encodes several fields in forms that look like something they are not: a
squawk arrives as a decimal float ("7010.00") but is a four-digit display code
where leading zeros matter, a coasting flag is blank-or-"COAST" while the
three staleness flags beside it are Y/N, and an absent track type is the
literal string "None".
"""

import csv
from pathlib import Path

import pytest

from ogn_utilities.artas_import import (
    COLUMNS,
    ImportError_,
    file_digest,
    in_area,
    parse_area,
    read_rows,
    to_coast_bool,
    to_squawk,
    to_timestamp_utc,
    to_track_type,
    to_yn_bool,
)

# The capture area, in the APRS form the ingester uses.
AREA = parse_area("a/52.2/-1.6/50.9/1.4")


def write_csv(path: Path, rows: list[dict], headers: list[str] | None = None) -> Path:
    headers = headers if headers is not None else [h for h, _, _ in COLUMNS]
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=headers)
        writer.writeheader()
        for row in rows:
            writer.writerow({h: row.get(h, "") for h in headers})
    return path


def fix(**overrides) -> dict:
    """One plausible ARTAS row, overridable per test."""
    row = {h: "" for h, _, _ in COLUMNS}
    row.update({
        "TrackUpdateTime": "2026-08-16 09:16:02.700",
        "040_trkno": "744",
        "010_sic": "252",
        "105_lat": "51.88012898",
        "105_long": "-0.55341482",
        "380_ac_id": "GLGCA",
        "060_md_A": "7010.00",
        "080_track_type": "MDS",
        "LoadDateTimeUTC": "2026-08-17 06:23:08.724683",
    })
    row.update(overrides)
    return row


# ------------------------------------------------------------ area filter --

def test_parse_area_reorders_the_aprs_corners():
    # APRS names them north/west/south/east; everything downstream wants
    # west/south/east/north, and getting this backwards would silently invert
    # the box rather than fail.
    assert parse_area("a/52.2/-1.6/50.9/1.4") == (-1.6, 50.9, 1.4, 52.2)


def test_parse_area_rejects_a_non_area_filter():
    with pytest.raises(ValueError, match="area filter"):
        parse_area("r/52.0/-1.0/100")


@pytest.mark.parametrize("lat, lon, expected", [
    (51.88, -0.55, True),    # Luton, comfortably inside
    (52.2, -1.6, True),      # exactly the north-west corner
    (50.9, 1.4, True),       # exactly the south-east corner
    (52.3, -0.55, False),    # north of it
    (50.8, -0.55, False),    # south of it
    (51.88, -1.7, False),    # west of it
    (51.88, 1.5, False),     # east of it
])
def test_in_area(lat, lon, expected):
    assert in_area(lat, lon, AREA) is expected


def test_a_row_with_no_position_is_not_in_area():
    assert in_area(None, None, AREA) is False


def test_rows_outside_the_area_are_dropped(tmp_path):
    path = write_csv(tmp_path / "mixed.csv", [
        fix(**{"040_trkno": "1", "105_lat": "51.88"}),   # inside
        fix(**{"040_trkno": "2", "105_lat": "10.00"}),   # far south
        fix(**{"040_trkno": "3", "105_lat": ""}),        # no position at all
    ])
    rows, read = read_rows(path, AREA)
    assert read == 3, "every line should be counted as read"
    assert len(rows) == 1, "only the one inside the area should be kept"


# --------------------------------------------------------- value cleanup --

@pytest.mark.parametrize("raw, expected", [
    ("7010.00", "7010"),
    ("22.00", "0022"),      # leading zeros are significant on a squawk
    ("0.00", "0000"),
    ("", None),
])
def test_squawk_is_a_four_digit_display_code(raw, expected):
    assert to_squawk(raw) == expected


def test_coast_is_blank_or_the_word_coast_not_y_n():
    assert to_coast_bool("COAST") is True
    assert to_coast_bool("") is False


@pytest.mark.parametrize("raw, expected", [("Y", True), ("N", False), ("", None)])
def test_staleness_flags_are_y_n(raw, expected):
    assert to_yn_bool(raw) is expected


def test_literal_none_track_type_is_an_absent_value():
    # A coasting track with no contributing sensor writes "None", which is not
    # a track type and must not reach the frontend's symbol lookup as one.
    assert to_track_type("None") is None
    assert to_track_type("MDS_PSR") == "MDS_PSR"


def test_timestamps_parse_with_and_without_fractional_seconds():
    with_fraction = to_timestamp_utc("2026-08-16 09:16:02.700")
    without = to_timestamp_utc("2026-08-16 09:16:02")
    assert with_fraction.tzinfo is not None, "must be tz-aware, the column is timestamptz"
    assert with_fraction.hour == 9 and with_fraction.microsecond == 700000
    assert without.second == 2


def test_an_unparseable_timestamp_is_an_error_not_a_silent_null():
    with pytest.raises(ValueError, match="unrecognised timestamp"):
        to_timestamp_utc("16/08/2026 09:16")


# -------------------------------------------------------- failure handling --

def test_a_missing_column_fails_the_file_and_names_it(tmp_path):
    headers = [h for h, _, _ in COLUMNS if h != "FileDate"]
    path = write_csv(tmp_path / "short.csv", [fix()], headers=headers)
    with pytest.raises(ImportError_, match="FileDate"):
        read_rows(path, AREA)


def test_an_unparseable_value_reports_its_line(tmp_path):
    path = write_csv(tmp_path / "bad.csv", [
        fix(),
        fix(**{"040_trkno": "745", "105_lat": "not-a-number"}),
    ])
    with pytest.raises(ImportError_, match="line 3"):
        read_rows(path, AREA)


# ------------------------------------------------------------------ digest --

def test_digest_identifies_contents_not_names(tmp_path):
    # The ledger keys on this: a renamed export is still a re-import, while an
    # edited one is genuinely new.
    a = write_csv(tmp_path / "a.csv", [fix()])
    renamed = write_csv(tmp_path / "b.csv", [fix()])
    edited = write_csv(tmp_path / "c.csv", [fix(**{"040_trkno": "999"})])

    assert file_digest(a) == file_digest(renamed)
    assert file_digest(a) != file_digest(edited)
