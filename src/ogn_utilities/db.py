import logging
import os
import time
from pathlib import Path

import psycopg
from dotenv import load_dotenv

log = logging.getLogger(__name__)

# Look for .env at the project root explicitly rather than letting python-dotenv
# search upward from the calling frame - that search depends on who imported us
# and fails outright when the caller has no file on disk. In a container the file
# won't exist and the environment is supplied by compose, which is fine.
_ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
if _ENV_FILE.is_file():
    load_dotenv(_ENV_FILE)


def connection_kwargs() -> dict[str, str]:
    return {
        "host": os.environ.get("POSTGRES_HOST", "localhost"),
        "port": os.environ.get("POSTGRES_PORT", "5432"),
        "user": os.environ["POSTGRES_USER"],
        "password": os.environ["POSTGRES_PASSWORD"],
        "dbname": os.environ["POSTGRES_DB"],
    }


def connect(autocommit: bool = True, attempts: int = 10, max_delay: float = 30.0) -> psycopg.Connection:
    """Connect to Postgres, retrying with exponential backoff.

    The ingester runs for months alongside a database that will occasionally
    restart, and compose brings both up at once - so "not there yet" and "gone
    for a moment" both have to be survivable rather than fatal.
    """
    delay = 1.0
    for attempt in range(1, attempts + 1):
        try:
            return psycopg.connect(**connection_kwargs(), autocommit=autocommit)
        except psycopg.OperationalError as e:
            if attempt == attempts:
                raise
            log.warning(
                "database connection failed (attempt %d/%d): %s - retrying in %.0fs",
                attempt, attempts, str(e).strip(), delay,
            )
            time.sleep(delay)
            delay = min(delay * 2, max_delay)
    raise AssertionError("unreachable")


def get_connection() -> psycopg.Connection:
    """Backwards-compatible alias.

    Each beacon is one independent row on a long-running stream - there is no
    multi-statement transaction to batch, and autocommit means a killed process
    never leaves an open transaction behind.
    """
    return connect(autocommit=True)
