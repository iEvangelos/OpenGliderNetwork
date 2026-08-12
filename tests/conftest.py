import json
from pathlib import Path

import pytest

from ogn_utilities.db import connect

FIXTURES = Path(__file__).parent / "fixtures" / "raw_beacons.jsonl"
PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def db_conn():
    """A database connection, skipping the test if there isn't one.

    attempts=1 matters: the default retries with backoff for about two minutes,
    which would stall the whole suite whenever the container is down.
    """
    try:
        conn = connect(autocommit=True, attempts=1)
    except Exception as e:
        pytest.skip(f"no database available: {type(e).__name__}")
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture(scope="session")
def raw_beacons() -> dict[str, str]:
    """Representative raw APRS lines, keyed by label.

    Drawn from a real capture, plus synthetic cases the capture happened not to
    contain (weather station, malformed packets, server banner).
    """
    return {
        record["label"]: record["raw"]
        for record in (json.loads(line) for line in FIXTURES.read_text().splitlines())
    }


@pytest.fixture(scope="session")
def full_capture() -> list[str]:
    """Every raw line from the local capture, if present.

    data/ is gitignored, so this is absent on a fresh clone and tests using it
    skip rather than fail.
    """
    capture = PROJECT_ROOT / "data" / "beacons.jsonl"
    if not capture.is_file():
        pytest.skip("data/beacons.jsonl not present (gitignored)")
    return [json.loads(line)["raw_message"] for line in capture.read_text().splitlines()]
