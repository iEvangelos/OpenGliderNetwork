"""Import decoded ARTAS (ASTERIX Cat 062) CSV exports into artas_positions.

ARTAS is never live here: it is requested after the fact, a window at a time,
and arrives as a decoded CSV. So the import is a person dropping files into a
folder and running this - not a listener like the OGN ingester.

    data/artas/incoming/    drop CSVs here
    data/artas/imported/    moved here once loaded
    data/artas/failed/      moved here if they could not be

Two things make re-running safe, and they catch different mistakes. The
artas_imports ledger refuses a file whose contents have been loaded before -
the same export dropped twice. The unique index on (time, track_number)
refuses individual fixes that are already present - two *different* exports
whose windows overlap. See db/migrations/007.

Positions outside the capture area are dropped at load rather than stored and
filtered later, so the ARTAS coverage matches the FLARM coverage by
construction. The area comes from OGN_APRS_FILTER, the same setting the
ingester uses, so the two cannot drift apart.

This writes, so it connects as the owner account and runs on the host, the
same way ogn-stats does, against the published Postgres port - never from the
API, which deliberately holds a read-only role.
"""

import argparse
import csv
import hashlib
import logging
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

import psycopg

from ogn_utilities.db import connect
from ogn_utilities.log import configure as configure_logging

log = logging.getLogger(__name__)

# Same default as ogn_live_feed_capture.APRS_FILTER, in the same
# "a/latNorth/lonWest/latSouth/lonEast" form, so one setting defines the
# capture area for both feeds.
DEFAULT_AREA_FILTER = "a/52.2/-1.6/50.9/1.4"


def artas_dir() -> Path:
    """data/artas, from $OGN_ARTAS_DIR or relative to the project root."""
    if env := os.environ.get("OGN_ARTAS_DIR"):
        return Path(env)
    # src/ogn_utilities/artas_import.py -> project root
    return Path(__file__).resolve().parents[2] / "data" / "artas"


def parse_area(spec: str) -> tuple[float, float, float, float]:
    """APRS-IS area filter -> (west, south, east, north) degrees.

    The APRS form names its corners in an unusual order (north/west then
    south/east), so it is converted once here rather than being re-read at
    every comparison.
    """
    parts = spec.strip().split("/")
    # Checked before the unpack, so an APRS-IS radius filter ("r/lat/lon/km")
    # - which is valid for the ingester but has no rectangle to import
    # against - is reported as the wrong *kind* of filter rather than as a
    # malformed one.
    if not parts or parts[0] != "a":
        raise ValueError(
            f"invalid OGN_APRS_FILTER {spec!r}: expected an area filter "
            f"('a/latNorth/lonWest/latSouth/lonEast'), got {parts[0]!r}"
        )
    try:
        _, north, west, south, east = parts
        return float(west), float(south), float(east), float(north)
    except ValueError as e:
        raise ValueError(f"invalid OGN_APRS_FILTER {spec!r}: {e}") from None


def area_filter() -> tuple[float, float, float, float]:
    return parse_area(os.environ.get("OGN_APRS_FILTER", DEFAULT_AREA_FILTER))


def in_area(lat: float | None, lon: float | None, box: tuple[float, float, float, float]) -> bool:
    west, south, east, north = box
    if lat is None or lon is None:
        return False
    return south <= lat <= north and west <= lon <= east


# --------------------------------------------------------------- transforms --

def blank_none(v: str) -> str | None:
    v = v.strip()
    return v if v else None


def to_float(v: str) -> float | None:
    v = blank_none(v)
    return float(v) if v is not None else None


def to_int(v: str) -> int | None:
    v = blank_none(v)
    return int(float(v)) if v is not None else None


def to_yn_bool(v: str) -> bool | None:
    v = blank_none(v)
    if v is None:
        return None
    return v.upper() == "Y"


def to_coast_bool(v: str) -> bool:
    # 080_coast is blank or the literal string "COAST" - not Y/N like the
    # other three staleness flags it sits next to.
    return blank_none(v) is not None


def to_flag_bool(v: str) -> bool | None:
    v = blank_none(v)
    if v is None:
        return None
    return v == "1"


def to_squawk(v: str) -> str | None:
    """4-digit squawk display code, zero-padded, decimal fraction dropped.

    Source arrives as a decimal-formatted float (e.g. "22.00", "7010.00").
    ATC always reads a squawk as 4 digits, 0-7 each; leading zeros matter, so
    this stays text rather than becoming a number.
    """
    v = blank_none(v)
    if v is None:
        return None
    return f"{int(float(v)):04d}"


def to_track_type(v: str) -> str | None:
    v = blank_none(v)
    # The export writes a literal "None" for a coasting track with no
    # contributing sensor, which is an absent value, not a track type.
    if v is None or v == "None":
        return None
    return v


def to_timestamp_utc(v: str) -> datetime | None:
    """TrackUpdateTime, e.g. "2026-08-16 09:16:02.700".

    Already the combined date+time the source system logged the fix at, so
    there is no need to stitch FileDate and the bare time-of-day fields
    together. Seconds may or may not carry a fraction.
    """
    v = blank_none(v)
    if v is None:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(v, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    raise ValueError(f"unrecognised timestamp {v!r}")


def to_date(v: str) -> str | None:
    return blank_none(v)


# (csv header, db column, transform)
COLUMNS = [
    ("TrackUpdateTime", "time", to_timestamp_utc),
    ("xxx_frame_time", "frame_time_of_day", blank_none),
    ("015_time", "track_time_of_day", blank_none),
    ("010_sic", "sic", to_int),
    ("040_trkno", "track_number", to_int),
    ("Flight_GUID", "flight_guid", blank_none),
    ("FlightIdentifier", "flight_identifier", blank_none),
    ("NewFlightFlag", "new_flight_flag", to_flag_bool),
    ("390_c_sign", "callsign", blank_none),
    ("380_ac_id", "ac_id", blank_none),
    ("MODE_390_c_sign", "callsign_validity", blank_none),
    ("380_md_S", "mode_s_address", blank_none),
    ("390_ac_typ", "aircraft_type", blank_none),
    ("105_lat", "latitude", to_float),
    ("105_long", "longitude", to_float),
    ("100_X_m", "x_m", to_float),
    ("100_Y_m", "y_m", to_float),
    ("060_md_A", "mode_a", to_squawk),
    ("136_md_C", "mode_c", to_float),
    ("135_calc_height", "calculated_height", to_float),
    ("380_SFL", "selected_flight_level", to_float),
    ("295_mc_age", "mode_c_age", to_float),
    ("295_ma_age", "mode_a_age", to_float),
    ("295_mds_mb_age", "mode_s_mb_age", to_float),
    ("M3A_1", "mode_3a_history_1", to_squawk),
    ("M3A_2", "mode_3a_history_2", to_squawk),
    ("M3A_3", "mode_3a_history_3", to_squawk),
    ("M3A_4", "mode_3a_history_4", to_squawk),
    ("M3A_5", "mode_3a_history_5", to_squawk),
    ("380_Ground_Speed_knots", "ground_speed_kt", to_float),
    ("xxx_calculated_ground_speed_knots", "calculated_ground_speed_kt", to_float),
    ("380_TAS_knots", "tas_kt", to_float),
    ("380_IAS_knots", "ias_kt", to_float),
    ("380_Mach", "mach", to_float),
    ("185_X_Vel_m_s", "x_velocity_m_s", to_float),
    ("185_Y_Vel_m_s", "y_velocity_m_s", to_float),
    ("220_rate_climb_ft_min", "rate_of_climb_fpm", to_float),
    ("380_BVR_ft_min", "barometric_vertical_rate_fpm", to_float),
    ("380_turn_direction", "turn_direction", blank_none),
    ("380_TAR_d_s", "turn_rate_deg_s", to_float),
    ("290_psr_age", "psr_age", to_float),
    ("290_ssr_age", "ssr_age", to_float),
    ("290_mds_age", "mds_age", to_float),
    ("080_coast", "coasting", to_coast_bool),
    ("080_psr_stale", "psr_stale", to_yn_bool),
    ("080_ssr_stale", "ssr_stale", to_yn_bool),
    ("080_mds_stale", "mds_stale", to_yn_bool),
    ("080_track_type", "track_type", to_track_type),
    ("RE_SICs", "reporting_sics", blank_none),
    ("Filename", "source_filename", blank_none),
    ("SectorName", "sector_name", blank_none),
    ("FIRName", "fir_name", blank_none),
    ("FileDate", "file_date", to_date),
    ("LoadDateTimeUTC", "load_time_utc", to_timestamp_utc),
]

DB_COLUMNS = [db_col for _, db_col, _ in COLUMNS]
REQUIRED_HEADERS = {csv_header for csv_header, _, _ in COLUMNS}


class ImportError_(Exception):
    """A file could not be imported. The message is shown to the operator."""


# ------------------------------------------------------------------ reading --

def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_rows(path: Path, box: tuple[float, float, float, float]) -> tuple[list[tuple], int]:
    """Parse one CSV into insertable tuples. Returns (rows, rows_read).

    Rows outside the capture area, or with no position at all, are dropped
    here - see the module docstring.
    """
    rows: list[tuple] = []
    read = 0
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        missing = REQUIRED_HEADERS - set(reader.fieldnames or [])
        if missing:
            # Loudly, rather than importing a file with silently absent
            # columns: a changed export format is something to look at, not
            # something to half-load.
            raise ImportError_(
                f"missing {len(missing)} expected column(s): {', '.join(sorted(missing))}"
            )

        lat_col, lon_col = "105_lat", "105_long"
        for line_no, line in enumerate(reader, start=2):
            read += 1
            try:
                if not in_area(to_float(line[lat_col]), to_float(line[lon_col]), box):
                    continue
                rows.append(tuple(t(line[h]) for h, _, t in COLUMNS))
            except (ValueError, KeyError, TypeError) as e:
                raise ImportError_(f"line {line_no}: {e}") from None
    return rows, read


# ------------------------------------------------------------------ writing --

def already_imported(conn: psycopg.Connection, digest: str) -> dict | None:
    row = conn.execute(
        "SELECT filename, row_count, imported_at FROM artas_imports WHERE content_sha256 = %s",
        (digest,),
    ).fetchone()
    return {"filename": row[0], "row_count": row[1], "imported_at": row[2]} if row else None


def insert_rows(conn: psycopg.Connection, rows: list[tuple]) -> int:
    """COPY the rows in, skipping any fix already present.

    COPY rather than executemany because a full-traffic export is a different
    scale from the single-aircraft test file: measured on this hardware, COPY
    runs at ~160k rows/s against ~4k for row-at-a-time inserts.

    COPY cannot itself ignore conflicts, so it lands in an UNLOGGED staging
    table first and moves across with ON CONFLICT DO NOTHING. That is what
    lets two exports with overlapping windows both be imported, each
    contributing only the fixes the other did not.
    """
    columns = ", ".join(DB_COLUMNS)
    conn.execute(
        f"CREATE TEMP TABLE artas_staging (LIKE artas_positions INCLUDING DEFAULTS) ON COMMIT DROP"
    )
    # geom is generated in artas_positions and cannot be copied into.
    with conn.cursor().copy(f"COPY artas_staging ({columns}) FROM STDIN") as copy:
        for row in rows:
            copy.write_row(row)

    inserted = conn.execute(
        f"INSERT INTO artas_positions ({columns}) "
        f"SELECT {columns} FROM artas_staging "
        f"ON CONFLICT (time, track_number) DO NOTHING"
    ).rowcount
    return inserted


def record_import(conn: psycopg.Connection, path: Path, digest: str,
                  inserted: int, read: int, rows: list[tuple]) -> None:
    times = [r[0] for r in rows if r[0] is not None]
    conn.execute(
        "INSERT INTO artas_imports "
        "(filename, content_sha256, row_count, rows_in_file, earliest, latest) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (path.name, digest, inserted, read,
         min(times) if times else None, max(times) if times else None),
    )


def import_file(conn: psycopg.Connection, path: Path,
                box: tuple[float, float, float, float], dry_run: bool) -> str:
    """Import one file in a single transaction. Returns a summary line."""
    digest = file_digest(path)
    if seen := already_imported(conn, digest):
        raise ImportError_(
            f"identical contents already imported as {seen['filename']!r} "
            f"on {seen['imported_at']:%Y-%m-%d %H:%M}Z ({seen['row_count']} rows)"
        )

    rows, read = read_rows(path, box)
    if not rows:
        raise ImportError_(f"no rows inside the capture area ({read} read)")

    if dry_run:
        conn.rollback()
        return f"{path.name}: would import {len(rows)} of {read} rows"

    inserted = insert_rows(conn, rows)
    record_import(conn, path, digest, inserted, read, rows)
    conn.commit()

    skipped = len(rows) - inserted
    detail = f"{inserted} rows from {read}"
    if skipped:
        detail += f" ({skipped} already present)"
    if read - len(rows):
        detail += f", {read - len(rows)} outside the area"
    return f"{path.name}: imported {detail}"


# -------------------------------------------------------------------- driver --

def run(directory: Path, dry_run: bool = False) -> int:
    """Import every CSV in incoming/. Returns the number of failures."""
    incoming = directory / "incoming"
    imported = directory / "imported"
    failed = directory / "failed"
    for d in (incoming, imported, failed):
        d.mkdir(parents=True, exist_ok=True)

    files = sorted(incoming.glob("*.csv"))
    if not files:
        log.info("nothing to import - drop CSV files in %s", incoming)
        return 0

    box = area_filter()
    log.info("importing %d file(s), capture area W%.3f S%.3f E%.3f N%.3f%s",
             len(files), *box, " (dry run)" if dry_run else "")

    failures = 0
    for path in files:
        # One transaction per file: a bad file leaves every earlier file
        # imported and recorded, the same way the migration runner does it.
        with connect(autocommit=False) as conn:
            try:
                log.info("%s", import_file(conn, path, box, dry_run))
            except (ImportError_, psycopg.Error, OSError) as e:
                conn.rollback()
                failures += 1
                log.error("%s: FAILED - %s", path.name, e)
                if not dry_run:
                    shutil.move(str(path), failed / path.name)
                continue
        if not dry_run:
            shutil.move(str(path), imported / path.name)

    log.info("done: %d imported, %d failed", len(files) - failures, failures)
    return failures


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Import ARTAS CSV exports dropped in data/artas/incoming."
    )
    parser.add_argument(
        "--dir", type=Path, default=None,
        help="the artas directory holding incoming/imported/failed "
             "(default: $OGN_ARTAS_DIR, else data/artas)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="report what each file would contribute, changing nothing",
    )
    args = parser.parse_args()

    configure_logging()
    raise SystemExit(1 if run(args.dir or artas_dir(), args.dry_run) else 0)


if __name__ == "__main__":
    main()
