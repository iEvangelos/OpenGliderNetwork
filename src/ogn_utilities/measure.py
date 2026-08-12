"""Measure what captured data actually costs on disk, compressed.

The compression ratio decides disk sizing and whether raw_message earns its
keep, and it cannot be guessed: TimescaleDB compresses in batches within each
segment, so a ratio measured on a small sample is badly pessimistic compared
with what production chunks achieve.

Works on a throwaway copy rather than the live hypertable, so it never blocks
ingestion and never leaves the real data compressed.
"""

import argparse
import logging
from typing import Any

import psycopg

from ogn_utilities.db import connect
from ogn_utilities.log import configure as configure_logging

log = logging.getLogger("ogn.measure")

SOURCE = "aircraft_positions"
SCRATCH = "zz_measure_scratch"


def insertable_columns(conn: psycopg.Connection) -> list[str]:
    """Every column except generated ones, which cannot be inserted into."""
    return [
        row[0]
        for row in conn.execute(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_name = %s AND is_generated = 'NEVER'
            ORDER BY ordinal_position
            """,
            (SOURCE,),
        ).fetchall()
    ]


def build_scratch(
    conn: psycopg.Connection, columns: list[str], chunk_interval: str, limit: int | None
) -> int:
    conn.execute(f"DROP TABLE IF EXISTS {SCRATCH}")
    conn.execute(f"CREATE TABLE {SCRATCH} (LIKE {SOURCE} INCLUDING GENERATED)")
    conn.execute(
        f"SELECT create_hypertable('{SCRATCH}', 'time', chunk_time_interval => %s::interval)",
        (chunk_interval,),
    )
    # Same indexes as the real table - they are a third of its size, so measuring
    # without them would flatter the result badly.
    conn.execute(f"CREATE INDEX ON {SCRATCH} (address, time DESC)")
    conn.execute(f"CREATE INDEX ON {SCRATCH} (beacon_type, time DESC)")
    conn.execute(f"CREATE INDEX ON {SCRATCH} (aircraft_type, time DESC)")
    conn.execute(f"CREATE INDEX ON {SCRATCH} USING GIST (geom)")

    column_list = ", ".join(columns)
    conn.execute(
        f"INSERT INTO {SCRATCH} ({column_list}) "
        f"SELECT {column_list} FROM {SOURCE} ORDER BY time"
        + (f" LIMIT {int(limit)}" if limit else "")
    )
    return conn.execute(f"SELECT count(*) FROM {SCRATCH}").fetchone()[0]


def compress_and_measure(conn: psycopg.Connection) -> dict[str, Any]:
    before = int(conn.execute(f"SELECT hypertable_size('{SCRATCH}')").fetchone()[0])
    conn.execute(
        f"ALTER TABLE {SCRATCH} SET (timescaledb.compress, "
        f"timescaledb.compress_segmentby = 'address', "
        f"timescaledb.compress_orderby = 'time DESC')"
    )
    conn.execute(f"SELECT compress_chunk(c, if_not_compressed => true) FROM show_chunks('{SCRATCH}') c")
    after = int(conn.execute(f"SELECT hypertable_size('{SCRATCH}')").fetchone()[0])
    chunks = conn.execute(f"SELECT count(*) FROM show_chunks('{SCRATCH}')").fetchone()[0]
    return {"before": before, "after": after, "chunks": chunks}


def run(conn: psycopg.Connection, chunk_interval: str, limit: int | None) -> dict[str, Any]:
    columns = insertable_columns(conn)
    results: dict[str, Any] = {"chunk_interval": chunk_interval}

    for label, cols in (
        ("with_raw_message", columns),
        ("without_raw_message", [c for c in columns if c != "raw_message"]),
    ):
        log.info("building scratch copy (%s)...", label)
        rows = build_scratch(conn, cols, chunk_interval, limit)
        log.info("  %s rows copied, compressing...", f"{rows:,}")
        measured = compress_and_measure(conn)
        measured["rows"] = rows
        measured["bytes_per_row_uncompressed"] = measured["before"] / rows if rows else 0
        measured["bytes_per_row_compressed"] = measured["after"] / rows if rows else 0
        measured["ratio"] = measured["before"] / measured["after"] if measured["after"] else 0
        results[label] = measured
        conn.execute(f"DROP TABLE {SCRATCH}")
        log.info("  done, scratch dropped")

    return results


# TimescaleDB compresses in batches of up to 1000 rows within each segment. With
# ~2000 distinct addresses in a day's data, a sample much smaller than this leaves
# segments a few rows deep, where per-batch overhead swamps any saving - the ratio
# can come out below 1.0, i.e. compression making the data bigger. That result says
# nothing about production.
MEANINGFUL_SAMPLE_ROWS = 200_000


def render(results: dict[str, Any], beacons_per_day: float) -> str:
    out = [
        "",
        f"Storage measurement (chunk interval {results['chunk_interval']})",
        "=" * 62,
    ]
    measured_rows = results["with_raw_message"]["rows"]
    if measured_rows < MEANINGFUL_SAMPLE_ROWS:
        out += [
            "",
            f"!! Only {measured_rows:,} rows measured. Below roughly "
            f"{MEANINGFUL_SAMPLE_ROWS:,} rows the segments are too thin for "
            "compression to pay for its own overhead, and the ratio below is",
            "   meaningless - possibly under 1.0. Run this against a full "
            "capture, not a sample.",
        ]
    for label in ("with_raw_message", "without_raw_message"):
        m = results[label]
        out += [
            "",
            f"{label.replace('_', ' ')}:",
            f"  rows measured      : {m['rows']:,} across {m['chunks']} chunk(s)",
            f"  uncompressed       : {_bytes(m['before'])}  ({m['bytes_per_row_uncompressed']:.0f} B/row)",
            f"  compressed         : {_bytes(m['after'])}  ({m['bytes_per_row_compressed']:.0f} B/row)",
            f"  ratio              : {m['ratio']:.1f}x",
        ]
        if beacons_per_day:
            yearly = m["bytes_per_row_compressed"] * beacons_per_day * 365
            out.append(f"  -> at {beacons_per_day:,.0f} beacons/day: "
                       f"{yearly / 1e9:.0f} GB/year compressed")

    a, b = results["with_raw_message"], results["without_raw_message"]
    if a["after"] and b["after"] and beacons_per_day:
        saved = (a["bytes_per_row_compressed"] - b["bytes_per_row_compressed"]) * beacons_per_day * 365
        out += [
            "",
            f"Dropping raw_message would save {saved / 1e9:.0f} GB/year compressed "
            f"({1 - b['bytes_per_row_compressed'] / a['bytes_per_row_compressed']:.0%} of each row).",
        ]
    return "\n".join(out)


def _bytes(n: float) -> str:
    size = float(n)
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--chunk-interval", default="1 day",
        help="chunk interval for the scratch hypertable (default: 1 day)",
    )
    parser.add_argument(
        "--limit", type=int,
        help="only copy this many rows. Omit to use everything - which needs "
             "temporary free disk roughly equal to the current table size.",
    )
    parser.add_argument(
        "--beacons-per-day", type=float, default=0,
        help="for the yearly projection; take this from ogn-stats",
    )
    args = parser.parse_args()

    configure_logging()

    with connect(autocommit=True) as conn:
        size = int(conn.execute(f"SELECT hypertable_size('{SOURCE}')").fetchone()[0])
        log.info("source table is %s; scratch copies need about that much free disk", _bytes(size))
        try:
            results = run(conn, args.chunk_interval, args.limit)
        finally:
            # Never leave a scratch table behind, even on Ctrl-C or an error.
            conn.execute(f"DROP TABLE IF EXISTS {SCRATCH}")

    print(render(results, args.beacons_per_day))


if __name__ == "__main__":
    main()
