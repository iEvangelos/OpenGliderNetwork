"""Sync the OGN device database into Postgres, preserving change history.

Run daily. Devices whose details are unchanged cost nothing; devices that
changed get their current version closed and a new one opened, so a position
recorded last month still resolves to the registration it had last month.

Roughly 36k devices are published, of which only a handful change on any given
day - so this writes a few hundred rows a day rather than re-inserting the whole
snapshot.
"""

import argparse
import hashlib
import json
import logging
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psycopg

from ogn_utilities.db import connect
from ogn_utilities.log import configure as configure_logging

log = logging.getLogger("ogn.ddb")

DDB_URL = "https://ddb.glidernet.org/download/?j=1&t=1"
REQUEST_TIMEOUT = 60

# Fields that constitute a device's identity. A change in any of them opens a
# new version; anything outside this tuple is not tracked over time.
IDENTITY_FIELDS = (
    "device_type",
    "aircraft_model",
    "registration",
    "cn",
    "tracked",
    "identified",
    "aircraft_type",
)

# A snapshot this much smaller than what we already hold suggests a truncated
# download or an upstream problem, not 20% of the world's gliders being retired
# overnight. Closing every missing device would be a lot of damage to undo.
MIN_EXPECTED_RATIO = 0.8

# ...but a ratio is only meaningful once there are enough devices for it to mean
# something. Against the ~36k the DDB publishes, a 20% drop is a strong signal;
# against a handful it is noise, and would block legitimate small syncs.
MIN_DEVICES_FOR_RATIO_CHECK = 100


def fetch(url: str = DDB_URL) -> list[dict[str, Any]]:
    log.info("downloading %s", url)
    request = urllib.request.Request(url, headers={"User-Agent": "ogn-livefeedtracker"})
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        payload = json.loads(response.read().decode("utf-8"))
    devices = payload["devices"] if isinstance(payload, dict) else payload
    if not isinstance(devices, list) or not devices:
        raise ValueError(f"unexpected DDB payload shape: {type(payload).__name__}")
    log.info("downloaded %d devices", len(devices))
    return devices


def as_bool(value: Any) -> bool | None:
    """The DDB serves 'Y'/'N' strings where the schema wants booleans."""
    if isinstance(value, bool):
        return value
    if value in ("Y", "y", "1", 1):
        return True
    if value in ("N", "n", "0", 0):
        return False
    return None


def normalise(device: dict[str, Any]) -> dict[str, Any] | None:
    """One raw DDB record into the shape of a ddb_device_versions row."""
    device_id = (device.get("device_id") or "").strip().upper()
    if not device_id:
        return None

    aircraft_type = device.get("aircraft_type")
    try:
        aircraft_type = int(aircraft_type) if aircraft_type not in (None, "") else None
    except (TypeError, ValueError):
        aircraft_type = None

    row = {
        "device_id": device_id,
        "device_type": (device.get("device_type") or "").strip() or None,
        "aircraft_model": (device.get("aircraft_model") or "").strip() or None,
        "registration": (device.get("registration") or "").strip() or None,
        "cn": (device.get("cn") or "").strip() or None,
        "tracked": as_bool(device.get("tracked")),
        "identified": as_bool(device.get("identified")),
        "aircraft_type": aircraft_type,
    }
    row["content_hash"] = content_hash(row)
    return row


def content_hash(row: dict[str, Any]) -> str:
    """Stable digest of the identity fields.

    Uses a separator that cannot occur inside the values, so that ('AB', None)
    and (None, 'AB') cannot collide.
    """
    joined = "\x1f".join("\x00" if row[f] is None else str(row[f]) for f in IDENTITY_FIELDS)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:32]


def sync(
    conn: psycopg.Connection,
    devices: list[dict[str, Any]],
    now: datetime,
    min_ratio: float = MIN_EXPECTED_RATIO,
) -> dict[str, int]:
    """Apply a snapshot, opening and closing versions as needed.

    Runs as one transaction: either the whole snapshot lands or none of it does,
    so a failure mid-run cannot leave devices closed but not reopened.
    """
    rows = [r for r in (normalise(d) for d in devices) if r is not None]
    if not rows:
        raise ValueError("snapshot contained no usable devices")

    duplicates = len(rows) - len({r["device_id"] for r in rows})
    if duplicates:
        # Later wins, matching "the last statement about a device is the truth".
        log.warning("snapshot had %d duplicate device_id(s); keeping the last of each", duplicates)
        rows = list({r["device_id"]: r for r in rows}.values())

    # conn.transaction() opens a real transaction block even on an autocommit
    # connection, so the close and the reopen below cannot land separately. Half
    # of this operation would leave devices closed but never reopened - every
    # affected aircraft silently losing its identity.
    with conn.transaction(), conn.cursor() as cur:
        existing = cur.execute(
            "SELECT count(*) FROM ddb_device_versions WHERE valid_to IS NULL"
        ).fetchone()[0]

        if existing >= MIN_DEVICES_FOR_RATIO_CHECK and len(rows) < existing * min_ratio:
            raise ValueError(
                f"snapshot has {len(rows)} devices but {existing} are currently open "
                f"(<{min_ratio:.0%}); refusing to close the difference. "
                f"Re-run to retry, or pass --force if the shrinkage is real."
            )

        # The first import backdates to -infinity so that positions captured
        # before device tracking started still resolve to an identity.
        opened_at = datetime.min.replace(tzinfo=timezone.utc) if not existing else now
        first_import = not existing

        cur.execute("""
            CREATE TEMP TABLE ddb_staging (
                device_id text PRIMARY KEY, device_type text, aircraft_model text,
                registration text, cn text, tracked boolean, identified boolean,
                aircraft_type smallint, content_hash text NOT NULL
            ) ON COMMIT DROP
        """)
        columns = ("device_id", *IDENTITY_FIELDS, "content_hash")
        with cur.copy(f"COPY ddb_staging ({','.join(columns)}) FROM STDIN") as copy:
            for row in rows:
                copy.write_row([row[c] for c in columns])

        # Close the open version of any device that changed or disappeared.
        cur.execute("""
            UPDATE ddb_device_versions v
            SET valid_to = %(now)s
            WHERE v.valid_to IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM ddb_staging s
                  WHERE s.device_id = v.device_id
                    AND s.content_hash = v.content_hash
              )
        """, {"now": now})
        closed = cur.rowcount

        # Open a version for every device that now has none: brand new devices,
        # and the ones just closed above because their details changed. Devices
        # that vanished from the snapshot stay closed.
        cur.execute(f"""
            INSERT INTO ddb_device_versions (
                device_id, valid_from, valid_to, {', '.join(IDENTITY_FIELDS)}, content_hash
            )
            SELECT s.device_id, %(from)s, NULL, {', '.join('s.' + f for f in IDENTITY_FIELDS)},
                   s.content_hash
            FROM ddb_staging s
            WHERE NOT EXISTS (
                SELECT 1 FROM ddb_device_versions v
                WHERE v.device_id = s.device_id AND v.valid_to IS NULL
            )
        """, {"from": opened_at})
        opened = cur.rowcount

        stats = {
            "devices_in_snapshot": len(rows),
            "versions_closed": closed,
            "versions_opened": opened,
            "unchanged": len(rows) - opened,
            "first_import": first_import,
        }

    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync the OGN device database into Postgres.")
    parser.add_argument("--url", default=DDB_URL)
    parser.add_argument(
        "--snapshot-dir",
        help="also write the raw JSON here, for debugging. The directory is "
             "created if needed; the sync no longer depends on it existing.",
    )
    parser.add_argument(
        "--force", action="store_true",
        help="apply the snapshot even if it is much smaller than current state",
    )
    args = parser.parse_args()

    configure_logging()

    try:
        devices = fetch(args.url)
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as e:
        log.error("could not fetch the device database: %s", e)
        raise SystemExit(1)

    if args.snapshot_dir:
        # The old version wrote to a hardcoded relative "data/" and crashed with
        # FileNotFoundError from any other working directory - and on a fresh
        # clone, where data/ is gitignored and therefore absent.
        directory = Path(args.snapshot_dir)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"ddb_snapshot_{datetime.now(timezone.utc):%Y%m%d}.json"
        path.write_text(json.dumps({"devices": devices}, indent=2), encoding="utf-8")
        log.info("wrote snapshot to %s", path)

    now = datetime.now(timezone.utc)
    with connect(autocommit=True) as conn:
        try:
            # sync() opens its own transaction; a ValueError inside it rolls the
            # whole thing back on the way out.
            stats = sync(conn, devices, now, min_ratio=0.0 if args.force else MIN_EXPECTED_RATIO)
        except ValueError as e:
            log.error("%s", e)
            raise SystemExit(1)

    if stats["first_import"]:
        log.info(
            "first import: opened %d device versions, backdated to -infinity",
            stats["versions_opened"],
        )
    else:
        log.info(
            "synced %d devices: %d changed or retired, %d new versions opened, %d unchanged",
            stats["devices_in_snapshot"], stats["versions_closed"],
            stats["versions_opened"], stats["unchanged"],
        )


if __name__ == "__main__":
    main()
