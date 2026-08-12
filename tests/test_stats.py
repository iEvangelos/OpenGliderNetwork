"""Tests for the capture report.

The report is the artifact carried off the capture box, so a rendering bug means
discovering after a 24-hour run that the numbers are unreadable. The integration
test below runs collect() and render() together, which is what catches the two
drifting apart.
"""

import json

import pytest

from ogn_utilities import stats


# --------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "seconds,expected",
    [
        (0, "0s"),
        (54, "54s"),
        (90, "1m 30s"),
        (3600, "1h 0m"),
        (86_400, "1d 0h 0m"),
        (95_400, "1d 2h 30m"),
    ],
)
def test_duration_formatting(seconds, expected):
    """A 54-second capture must not render as '0h 0m'."""
    assert stats._duration(seconds) == expected


@pytest.mark.parametrize(
    "value,expected",
    [(512, "512.0 B"), (2048, "2.0 kB"), (5 * 1024**3, "5.0 GB")],
)
def test_byte_formatting(value, expected):
    assert stats._bytes(value) == expected


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def test_render_handles_an_empty_table():
    assert "empty" in stats.render({"rows": 0, "generated_at": "now"})


def test_collect_and_render_agree(db_conn):
    """Guards against collect() renaming a key that render() still reads.

    Both rendering bugs found while building this were exactly that.
    """
    report = stats.collect(db_conn)
    text = stats.render(report)
    assert isinstance(text, str)
    if report.get("rows"):
        for heading in ("Volume", "Storage", "Duplication", "Population", "Data quality"):
            assert heading in text


def test_report_is_json_serialisable(db_conn):
    """The JSON form is what gets pasted into a conversation."""
    report = stats.collect(db_conn)
    round_tripped = json.loads(json.dumps(report))
    assert round_tripped["rows"] == report["rows"]


def test_listening_time_never_exceeds_wall_clock(db_conn):
    """Listening time is derived from gaps; it cannot outrun the capture window."""
    report = stats.collect(db_conn)
    if not report.get("rows"):
        pytest.skip("no rows captured yet")
    volume = report["volume"]
    assert volume["listening_seconds"] <= volume["wall_clock_seconds"] + 1


def test_intermittent_capture_is_reported_as_multiple_sessions(db_conn):
    """A restart must be visible, not averaged into a misleadingly low rate."""
    report = stats.collect(db_conn)
    if not report.get("rows"):
        pytest.skip("no rows captured yet")
    volume = report["volume"]
    assert volume["capture_sessions"] >= 1
    # If wall clock greatly exceeds listening time, the tool must have noticed
    # more than one session rather than dividing rows by the whole span.
    if volume["wall_clock_seconds"] > volume["listening_seconds"] * 10:
        assert volume["capture_sessions"] > 1
