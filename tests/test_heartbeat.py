"""Tests for the ingest liveness heartbeat.

`restart: unless-stopped` restarts a process that has died. It cannot see one
that is alive and connected but receiving nothing - which is the failure mode
that loses data silently, and the one this file exists to make visible.
"""

import logging

import pytest

from ogn_utilities import ogn_live_feed_capture
from ogn_utilities.ogn_live_feed_capture import (
    BeaconWriter,
    Heartbeat,
    IngestStats,
    process_beacon,
)


class FakeClock:
    """Stands in for the module's `time` so the rate limiter can be driven.

    Reading the real monotonic clock made the rate-limit test depend on how long
    the machine had been awake: its zero is the boot (on macOS, the last wake),
    so on a freshly woken laptop every reading is smaller than an hour-long
    interval and the beat under test never happened.
    """

    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(ogn_live_feed_capture, "time", fake)
    return fake


def test_disabled_when_no_path_configured():
    """Unset OGN_HEARTBEAT_FILE must be a no-op, not a crash."""
    Heartbeat(None).beat()  # must not raise


def test_beat_creates_the_file(tmp_path):
    path = tmp_path / "beat"
    Heartbeat(str(path), interval=0).beat()
    assert path.exists()


def test_first_beat_is_never_rate_limited(tmp_path, clock):
    """The clock reads near zero right after boot, which is not "just beaten".

    A container starting on a freshly booted host would otherwise write no
    heartbeat at all for its first `interval` seconds, while the healthcheck is
    already reading a file that isn't there.
    """
    path = tmp_path / "beat"
    Heartbeat(str(path), interval=3600).beat()
    assert path.exists()


def test_beat_is_rate_limited(tmp_path, clock):
    """At ~50 beacons/s an untimed touch is 50 filesystem writes a second."""
    path = tmp_path / "beat"
    heartbeat = Heartbeat(str(path), interval=3600)
    heartbeat.beat()
    first = path.stat().st_mtime_ns

    path.unlink()
    clock.now += 3599
    for _ in range(100):
        heartbeat.beat()
    # Nothing was written again inside the interval, so the file stays gone.
    assert not path.exists()

    clock.now += 1  # interval elapsed
    heartbeat.beat()
    assert path.exists()
    assert path.stat().st_mtime_ns >= first


def test_unwritable_path_warns_once_and_keeps_going(tmp_path, caplog):
    """A monitoring problem must not stop the capture."""
    heartbeat = Heartbeat(str(tmp_path / "no-such-dir" / "beat"), interval=0)
    with caplog.at_level(logging.WARNING, logger="ogn.ingest"):
        for _ in range(5):
            heartbeat.beat()  # must not raise
    assert len(caplog.records) == 1


def test_position_beacons_beat(tmp_path, raw_beacons):
    path = tmp_path / "beat"
    writer = BeaconWriter(IngestStats(Heartbeat(str(path), interval=0)))
    writer.write = lambda beacon: None
    process_beacon(raw_beacons["flarm_basic"], writer)
    assert path.exists()


def test_keepalives_and_status_do_not_beat(tmp_path, raw_beacons):
    """Only real position traffic counts as the feed being alive.

    APRS-IS keeps sending server keepalives on a connection that is delivering
    no beacons at all, so treating those as liveness would mask exactly the
    failure this is meant to catch.
    """
    path = tmp_path / "beat"
    writer = BeaconWriter(IngestStats(Heartbeat(str(path), interval=0)))
    writer.write = lambda beacon: None
    for label in ("server_banner", "status_full", "malformed_garbage"):
        process_beacon(raw_beacons[label], writer)
    assert not path.exists()


def test_beat_happens_even_when_the_database_is_down(tmp_path, raw_beacons):
    """Feed liveness and database health are different failures.

    Beating only on successful writes would have a healthcheck restart the
    ingester during a database outage, when its feed is perfectly healthy and
    the circuit breaker is already handling it.
    """
    path = tmp_path / "beat"
    writer = BeaconWriter(IngestStats(Heartbeat(str(path), interval=0)))

    def explode(beacon):
        raise RuntimeError("database on fire")

    writer.write = explode
    process_beacon(raw_beacons["flarm_basic"], writer)
    assert path.exists()
    assert writer.stats.counts["error.handler"] == 1
