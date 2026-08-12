"""Summarise what a capture actually collected, as a portable report.

The capture stack runs on a Linux box; the analysis happens somewhere else. At
~49 beacons/s the container logs are far too large to move around, so this reads
the database directly and emits a compact report - text for reading, JSON for
pasting into a conversation.

Its immediate job is to answer the Phase 0 sizing questions: what the real
diurnal volume curve looks like, how many bytes a row costs, how much of the
feed is duplicate observations, and how the volume splits by source.
"""

import argparse
import json
import logging
from datetime import datetime, timedelta
from typing import Any

import psycopg

from ogn_utilities.db import connect
from ogn_utilities.log import configure as configure_logging

log = logging.getLogger(__name__)

TABLE = "aircraft_positions"


def scalar(conn: psycopg.Connection, sql: str, default: Any = None) -> Any:
    row = conn.execute(sql).fetchone()
    return default if row is None or row[0] is None else row[0]


def collect(conn: psycopg.Connection) -> dict[str, Any]:
    report: dict[str, Any] = {"generated_at": datetime.now().astimezone().isoformat()}

    # ---- coverage -------------------------------------------------------
    row = conn.execute(f"""
        SELECT count(*), min(time), max(time), min(received_at), max(received_at)
        FROM {TABLE}
    """).fetchone()
    rows, min_time, max_time, first_recv, last_recv = row
    report["rows"] = rows
    if not rows:
        return report

    # received_at spans real listening time; "time" can be skewed by stale beacons.
    span = (last_recv - first_recv).total_seconds() if first_recv and last_recv else 0
    report["window"] = {
        "first_received": first_recv.isoformat() if first_recv else None,
        "last_received": last_recv.isoformat() if last_recv else None,
        "span_seconds": round(span),
        "span_human": _duration(span),
        "beacon_time_min": min_time.isoformat() if min_time else None,
        "beacon_time_max": max_time.isoformat() if max_time else None,
    }

    # ---- volume ---------------------------------------------------------
    # Rates must be computed over time actually spent listening, not wall-clock
    # span. The ingester may have been stopped and restarted, and dividing a
    # burst of beacons by the hours between bursts understates the rate by
    # orders of magnitude. A minute holding at least one beacon counts as a
    # minute of listening.
    hourly = conn.execute(f"""
        SELECT time_bucket('1 hour', received_at) AS hour,
               count(*),
               count(DISTINCT date_trunc('minute', received_at)) AS active_minutes
        FROM {TABLE} WHERE received_at IS NOT NULL
        GROUP BY 1 ORDER BY 1
    """).fetchall()
    report["hourly"] = [
        {"hour": h.isoformat(), "rows": n, "active_minutes": mins} for h, n, mins in hourly
    ]

    # Sum the gaps between consecutive beacons, discarding any longer than
    # IDLE_GAP as downtime. At tens of beacons a second the gaps are milliseconds,
    # so this measures listening time to the second - where counting whole active
    # minutes would round a 32-second run up to a minute and understate the rate.
    # Costs a sort over received_at; acceptable for a report run by hand.
    row = conn.execute(f"""
        WITH deltas AS (
            SELECT received_at - lag(received_at) OVER (ORDER BY received_at) AS gap
            FROM {TABLE} WHERE received_at IS NOT NULL
        )
        SELECT COALESCE(EXTRACT(EPOCH FROM sum(gap) FILTER (WHERE gap <= interval '60 seconds')), 0),
               count(*) FILTER (WHERE gap IS NULL OR gap > interval '60 seconds')
        FROM deltas
    """).fetchone()
    listening, sessions = float(row[0]), int(row[1])

    # Only hours that were listened to end to end can be compared with each other.
    full_hours = [n for _, n, mins in hourly if mins >= 59]
    report["volume"] = {
        "listening_seconds": listening,
        "listening_human": _duration(listening),
        "wall_clock_seconds": round(span),
        "capture_sessions": sessions,
        "observed_rate_per_second": round(rows / listening, 2) if listening else None,
        "full_hours_observed": len(full_hours),
        "peak_full_hour": max(full_hours) if full_hours else None,
        "quiet_full_hour": min(full_hours) if full_hours else None,
        "mean_full_hour": round(sum(full_hours) / len(full_hours)) if full_hours else None,
    }

    # ---- storage --------------------------------------------------------
    total_bytes = int(scalar(conn, f"SELECT hypertable_size('{TABLE}')", 0))
    detail = conn.execute(
        f"SELECT sum(table_bytes), sum(index_bytes), sum(toast_bytes) "
        f"FROM hypertable_detailed_size('{TABLE}')"
    ).fetchone()
    # sum() over bigint returns numeric, which psycopg maps to Decimal - and
    # Decimal is not JSON serialisable, which would break --json.
    table_bytes, index_bytes, toast_bytes = (int(x or 0) for x in detail)
    report["storage"] = {
        "total_bytes": total_bytes,
        "total_human": _bytes(total_bytes),
        "table_bytes": table_bytes,
        "index_bytes": index_bytes,
        "toast_bytes": toast_bytes,
        "bytes_per_row": round(total_bytes / rows, 1),
        "index_share": round(index_bytes / total_bytes, 3) if total_bytes else None,
        "chunks": scalar(conn, f"SELECT count(*) FROM show_chunks('{TABLE}')", 0),
    }

    comp = conn.execute(f"""
        SELECT total_chunks, number_compressed_chunks,
               before_compression_total_bytes, after_compression_total_bytes
        FROM hypertable_compression_stats('{TABLE}')
    """).fetchone()
    if comp and comp[1]:
        total_chunks, n_comp, before, after = (int(x or 0) for x in comp)
        report["compression"] = {
            "chunks_compressed": n_comp,
            "chunks_total": total_chunks,
            "before_bytes": before,
            "after_bytes": after,
            "ratio": round(before / after, 2) if after else None,
        }
    else:
        # Compression starts at 7 days, so a short capture never reaches it.
        report["compression"] = {"chunks_compressed": 0, "note": "no chunks old enough yet"}

    # ---- duplication ----------------------------------------------------
    # The same fix heard by N ground stations is N rows. That is deliberate, but
    # it means raw row counts overstate distinct positions by ~1.7x.
    distinct_fixes = scalar(conn, f"""
        SELECT count(*) FROM (
            SELECT DISTINCT address, time FROM {TABLE}
            WHERE beacon_type IS DISTINCT FROM 'receiver'
        ) t
    """, 0)
    aircraft_rows = scalar(
        conn, f"SELECT count(*) FROM {TABLE} WHERE beacon_type IS DISTINCT FROM 'receiver'", 0
    )
    report["duplication"] = {
        "aircraft_rows": aircraft_rows,
        "distinct_fixes": distinct_fixes,
        "receivers_per_fix": round(aircraft_rows / distinct_fixes, 2) if distinct_fixes else None,
    }

    # ---- population -----------------------------------------------------
    report["population"] = {
        "distinct_addresses": scalar(conn, f"SELECT count(DISTINCT address) FROM {TABLE}", 0),
        "distinct_receiver_names": scalar(
            conn, f"SELECT count(DISTINCT receiver_name) FROM {TABLE}", 0
        ),
        "receivers_table_rows": scalar(conn, "SELECT count(*) FROM receivers", 0),
        "receivers_seen_last_hour": scalar(
            conn, "SELECT count(*) FROM receivers WHERE last_seen > now() - interval '1 hour'", 0
        ),
    }

    # ---- source mix (drives the keep-or-drop-ADS-B decision) ------------
    report["by_dstcall"] = [
        {"dstcall": d, "rows": n, "share": round(n / rows, 4)}
        for d, n in conn.execute(f"""
            SELECT dstcall, count(*) FROM {TABLE}
            GROUP BY 1 ORDER BY 2 DESC LIMIT 15
        """).fetchall()
    ]
    report["by_beacon_type"] = [
        {"beacon_type": b, "rows": n, "share": round(n / rows, 4)}
        for b, n in conn.execute(f"""
            SELECT beacon_type, count(*) FROM {TABLE}
            GROUP BY 1 ORDER BY 2 DESC
        """).fetchall()
    ]
    report["by_address_type"] = [
        {"address_type": a, "rows": n}
        for a, n in conn.execute(f"""
            SELECT address_type, count(*) FROM {TABLE}
            GROUP BY 1 ORDER BY 2 DESC
        """).fetchall()
    ]

    # ---- data quality ---------------------------------------------------
    quality = conn.execute(f"""
        SELECT count(*) FILTER (WHERE time < received_at - interval '10 minutes'),
               count(*) FILTER (WHERE time > received_at + interval '60 seconds'),
               count(*) FILTER (WHERE latitude IS NULL OR longitude IS NULL),
               count(*) FILTER (WHERE altitude IS NULL),
               count(*) FILTER (WHERE address IS NULL),
               count(*) FILTER (WHERE address IS NOT NULL
                                  AND address !~ '^[0-9A-F]{{6}}$'),
               max(extract(epoch FROM (received_at - time)))
        FROM {TABLE}
    """).fetchone()
    stale, future, no_pos, no_alt, station, non_hex, max_lag = quality
    report["quality"] = {
        "stale_over_10min": stale,
        "stale_share": round(stale / rows, 5),
        "future_beyond_tolerance": future,
        "missing_position": no_pos,
        "missing_altitude": no_alt,
        # Expected: ground station and weather beacons have no device address.
        "station_beacons": station,
        "station_share": round(station / rows, 4),
        # Not expected: a non-null address that is not a 6-char hex device id.
        "non_hex_address": non_hex,
        "max_lag_seconds": round(max_lag) if max_lag is not None else None,
    }

    # ---- projections ----------------------------------------------------
    if listening and total_bytes:
        bytes_per_row = total_bytes / rows
        rate = rows / listening
        full_day_basis = len(full_hours) >= 20
        # Two projections: extrapolating the observed rate flat across 24h, and -
        # only once a full day has actually been seen - the real measured day.
        per_day_flat = rate * 86400
        report["projection"] = {
            "basis": f"{_duration(listening)} of listening across {sessions} session(s)",
            "covers_full_day": full_day_basis,
            "beacons_per_day_if_rate_held": round(per_day_flat),
            "uncompressed_gb_per_year_if_rate_held": round(
                per_day_flat * 365 * bytes_per_row / 1e9, 1
            ),
            "note": (
                "measured across a full day"
                if full_day_basis
                else "EXTRAPOLATED from a partial day - the overnight curve is "
                     "unknown, so this is an upper bound if capture ran at peak"
            ),
        }
    return report


def render(report: dict[str, Any]) -> str:
    if not report.get("rows"):
        return "aircraft_positions is empty - nothing to report."

    out: list[str] = []

    def section(title: str) -> None:
        out.append(f"\n{title}\n{'-' * len(title)}")

    w = report["window"]
    out.append(f"OGN capture report - generated {report['generated_at']}")
    out.append(f"rows: {report['rows']:,}")
    out.append(f"listening window: {w['first_received']} -> {w['last_received']}  ({w['span_human']})")

    v = report["volume"]
    section("Volume")
    out.append(f"  time spent listening    : {v['listening_human']}"
               f"  (wall clock {_duration(v['wall_clock_seconds'])})")
    out.append(f"  capture sessions        : {v['capture_sessions']}"
               + ("   <- ingester restarted, or ran intermittently"
                  if v["capture_sessions"] > 1 else ""))
    out.append(f"  observed rate           : {v['observed_rate_per_second']}/s")
    if v["full_hours_observed"]:
        out.append(f"  full hours observed     : {v['full_hours_observed']}")
        out.append(f"  peak / mean / quiet     : {v['peak_full_hour']:,}"
                   f" / {v['mean_full_hour']:,} / {v['quiet_full_hour']:,} beacons per hour")
    else:
        out.append("  full hours observed     : 0   <- no hour was listened to end "
                   "to end, so no diurnal curve yet")

    if report.get("hourly"):
        section("Hourly profile (UTC, by receipt time)")
        peak = max(h["rows"] for h in report["hourly"]) or 1
        for entry in report["hourly"]:
            bar = "#" * max(1, round(40 * entry["rows"] / peak))
            partial = "" if entry["active_minutes"] >= 59 else \
                f"  (listened {entry['active_minutes']}/60 min)"
            out.append(f"  {entry['hour'][11:16]}  {entry['rows']:>8,}  {bar}{partial}")

    s = report["storage"]
    section("Storage")
    out.append(f"  total          : {s['total_human']}  ({s['bytes_per_row']} bytes/row)")
    out.append(f"  table / index  : {_bytes(s['table_bytes'])} / {_bytes(s['index_bytes'])}"
               f"  (indexes are {s['index_share']:.0%} of total)" if s["index_share"] else "")
    out.append(f"  chunks         : {s['chunks']}")
    c = report["compression"]
    if c.get("chunks_compressed"):
        out.append(f"  compression    : {c['ratio']}x over {c['chunks_compressed']}/{c['chunks_total']} chunks")
    else:
        out.append(f"  compression    : {c.get('note', 'none')}")

    d = report["duplication"]
    section("Duplication")
    out.append(f"  aircraft rows  : {d['aircraft_rows']:,}")
    out.append(f"  distinct fixes : {d['distinct_fixes']:,}")
    out.append(f"  receivers/fix  : {d['receivers_per_fix']}")

    p = report["population"]
    section("Population")
    out.append(f"  distinct addresses      : {p['distinct_addresses']:,}")
    out.append(f"  distinct receiver names : {p['distinct_receiver_names']:,}")
    out.append(f"  receivers table         : {p['receivers_table_rows']:,} "
               f"({p['receivers_seen_last_hour']} seen in the last hour)")

    section("Source mix")
    for entry in report["by_dstcall"][:10]:
        out.append(f"  {entry['dstcall'] or '(null)':<12} {entry['rows']:>9,}  {entry['share']:>6.1%}")
    out.append("  by beacon_type:")
    for entry in report["by_beacon_type"]:
        out.append(f"    {entry['beacon_type'] or '(null)':<14} {entry['rows']:>9,}  {entry['share']:>6.1%}")
    # address_type decides whether a row can join the OGN device database at all:
    # 1=ICAO, 2=FLARM, 3=OGN. ICAO-addressed traffic is mostly ADS-B and mostly
    # absent from the DDB.
    out.append("  by address_type (1=ICAO 2=FLARM 3=OGN, null=receiver/weather):")
    for entry in report["by_address_type"]:
        label = {1: "1 ICAO", 2: "2 FLARM", 3: "3 OGN"}.get(entry["address_type"], str(entry["address_type"]))
        out.append(f"    {label:<14} {entry['rows']:>9,}")

    q = report["quality"]
    section("Data quality")
    out.append(f"  stale >10min            : {q['stale_over_10min']:,} ({q['stale_share']:.3%})")
    out.append(f"  future beyond tolerance : {q['future_beyond_tolerance']:,}")
    out.append(f"  max lag observed        : {q['max_lag_seconds']}s")
    out.append(f"  missing position        : {q['missing_position']:,}")
    out.append(f"  station beacons         : {q['station_beacons']:,} ({q['station_share']:.2%})"
               "   <- no device address, as expected")
    out.append(f"  non-hex address         : {q['non_hex_address']:,}"
               + ("   <- unexpected, should be 0" if q["non_hex_address"] else ""))

    if pr := report.get("projection"):
        section("Projection")
        out.append(f"  basis                   : {pr['basis']}")
        out.append(f"  beacons/day             : {pr['beacons_per_day_if_rate_held']:,}")
        out.append(f"  uncompressed GB/year    : {pr['uncompressed_gb_per_year_if_rate_held']}")
        out.append(f"  {pr['note']}")

    return "\n".join(line for line in out if line != "")


def _bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _duration(seconds: float) -> str:
    days, rem = divmod(int(seconds), 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    # Short captures need seconds, or a 54-second run reads as "0h 0m".
    return f"{minutes}m {secs}s" if minutes else f"{secs}s"


def main() -> None:
    parser = argparse.ArgumentParser(description="Summarise the captured OGN data.")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of text")
    parser.add_argument("--output", "-o", help="write to this file as well as stdout")
    args = parser.parse_args()

    configure_logging(logging.WARNING)

    with connect(autocommit=True) as conn:
        report = collect(conn)

    text = json.dumps(report, indent=2) if args.json else render(report)
    print(text)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")


if __name__ == "__main__":
    main()
