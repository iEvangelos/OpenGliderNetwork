"""Shared logging setup.

Everything timestamped in this system is UTC: beacon times, receipt times, the
hypertable's time dimension. Logging in server-local time means every attempt to
line a log line up against a row needs mental arithmetic, and the offset silently
changes twice a year - on a process that is meant to run for months.
"""

import logging
import os
import time

FORMAT = "%(asctime)sZ %(levelname)-7s %(name)s: %(message)s"


def configure(level: str | int | None = None) -> None:
    logging.basicConfig(
        level=level or os.environ.get("OGN_LOG_LEVEL", "INFO").upper(),
        format=FORMAT,
    )
    # basicConfig has already built the formatter, so set the converter on the
    # class to catch it and everything created later.
    logging.Formatter.converter = time.gmtime
