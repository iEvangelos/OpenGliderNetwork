"""Convert AIXM 5.1 airspace and aerodromes into GeoJSON for the map.

Run against an AIP dataset to produce web/static/airspace.geojson and
web/static/aerodromes.geojson:

    ogn-airspace EG_AIP_DS_FULL_20260806.xml

The AIP is republished every AIRAC cycle (28 days), so this is a manual step
rather than part of the stack - the boundaries move rarely and the map should
not depend on a 69 MB file being present at runtime.

The one genuinely awkward part is arcs; see resolve_arc_directions.
"""

import argparse
import itertools
import json
import logging
import math
import sys
from pathlib import Path
from typing import Any, Iterator
from xml.etree import ElementTree as ET

from ogn_utilities.log import configure as configure_logging

log = logging.getLogger("ogn.airspace")

AIXM = "{http://www.aixm.aero/schema/5.1}"
GML = "{http://www.opengis.net/gml/3.2}"

# Controlled airspace only. The AIP also carries hundreds of danger, restricted
# and radio-advisory areas, which would bury the traffic the map exists to show.
DEFAULT_TYPES = ("CTA", "CTR", "TMA")

EARTH_RADIUS_NM = 3440.065

# Arc densification step. At the largest radius in the dataset a 2 degree step
# leaves the chord under 5 m from the true arc, which is far below the accuracy
# the source coordinates are published to.
ARC_STEP_DEG = 2.0
MIN_ARC_POINTS = 4

# Brute-forcing arc directions is 2^n per ring. Every ring in the UK AIP has at
# most four, but the cap keeps a malformed file from hanging the converter.
MAX_ARCS_BRUTE_FORCE = 6

# Five decimal places is about a metre - already finer than the AIP's own
# published accuracy, and it keeps the output a few hundred KB rather than MB.
COORD_PRECISION = 5

# Rings whose published vertices cross no matter which way the arcs are drawn.
UNRESOLVED: list[int] = []


def destination(lat: float, lon: float, bearing_deg: float, distance_nm: float) -> tuple[float, float]:
    """Point at a true bearing and distance from a start point, on a sphere."""
    bearing = math.radians(bearing_deg)
    angular = distance_nm / EARTH_RADIUS_NM
    lat1, lon1 = math.radians(lat), math.radians(lon)
    lat2 = math.asin(
        math.sin(lat1) * math.cos(angular)
        + math.cos(lat1) * math.sin(angular) * math.cos(bearing)
    )
    lon2 = lon1 + math.atan2(
        math.sin(bearing) * math.sin(angular) * math.cos(lat1),
        math.cos(angular) - math.sin(lat1) * math.sin(lat2),
    )
    return math.degrees(lat2), math.degrees(lon2)


def segment_points(segment: ET.Element) -> list[tuple[float, float]]:
    """Vertices of a GeodesicString or LineStringSegment, as (lat, lon)."""
    points = []
    for holder in segment.findall(GML + "pointProperty"):
        pos = holder.find(f".//{GML}pos")
        if pos is not None and pos.text:
            lat, lon = (float(v) for v in pos.text.split())
            points.append((lat, lon))
    return points


def arc_parameters(segment: ET.Element) -> tuple[float, float, float, float, float]:
    """Centre, radius and start/end bearings of an arc or circle segment.

    Angles are true bearings clockwise from north, not the counterclockwise-
    from-east convention GML nominally specifies. Checked against the vertices
    the arcs join: read as bearings the endpoints land a median 80 m from their
    neighbouring vertex, which is the published coordinate rounding; read the
    GML way they land tens of nautical miles out.
    """
    pos = segment.find(f".//{GML}pos")
    lat, lon = (float(v) for v in pos.text.split())
    radius = float(segment.find(GML + "radius").text)
    start = segment.find(GML + "startAngle")
    end = segment.find(GML + "endAngle")
    start_deg = float(start.text) if start is not None else 0.0
    end_deg = float(end.text) if end is not None else 360.0
    return lat, lon, radius, start_deg, end_deg


def arc_points(segment: ET.Element, clockwise: bool) -> list[tuple[float, float]]:
    lat, lon, radius, start, end = arc_parameters(segment)
    sweep = (end - start) % 360 if clockwise else -((start - end) % 360)
    steps = max(MIN_ARC_POINTS, int(abs(sweep) / ARC_STEP_DEG))
    return [destination(lat, lon, start + sweep * i / steps, radius) for i in range(steps + 1)]


def circle_points(segment: ET.Element) -> list[tuple[float, float]]:
    lat, lon, radius, _, _ = arc_parameters(segment)
    steps = int(360 / ARC_STEP_DEG)
    ring = [destination(lat, lon, 360 * i / steps, radius) for i in range(steps)]
    return ring + [ring[0]]


def _crosses(a, b, c, d) -> bool:
    """True if segments ab and cd properly cross (shared endpoints do not count)."""

    def side(p, q, r):
        v = (q[1] - p[1]) * (r[0] - p[0]) - (q[0] - p[0]) * (r[1] - p[1])
        return 0 if abs(v) < 1e-13 else (1 if v > 0 else -1)

    return side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0


def is_simple(ring: list[tuple[float, float]]) -> bool:
    edges = len(ring) - 1
    for i in range(edges):
        for j in range(i + 2, edges):
            if i == 0 and j == edges - 1:
                continue
            if _crosses(ring[i], ring[i + 1], ring[j], ring[j + 1]):
                return False
    return True


def resolve_arc_directions(segments: list[ET.Element]) -> list[bool]:
    """Decide which way round each arc in a ring is drawn.

    AIXM records an arc as a centre, a radius and two bearings, which fixes both
    endpoints but not which of the two possible arcs joins them. Nothing in the
    file says: there is no direction attribute, and neither "always clockwise"
    nor "always the minor arc" holds - the UK AIP contains genuine major arcs
    where a CTA wraps most of the way round an airport, and genuine minor ones
    whose bearings happen to be ordered the other way.

    What does hold is that an airspace boundary cannot cross itself. So try both
    directions for every arc and keep the combinations that close into a simple
    ring; where several do, prefer the smaller sweep, which is the commoner
    shape by a wide margin. This resolves every ring in the UK AIP.
    """
    arcs = [i for i, s in enumerate(segments) if s.tag == GML + "ArcByCenterPoint"]
    if not arcs:
        return []
    if len(arcs) > MAX_ARCS_BRUTE_FORCE:
        log.warning("ring has %d arcs; defaulting each to the minor sweep", len(arcs))
        return [_minor_is_clockwise(segments[i]) for i in arcs]

    fixed = {i: segment_points(s) for i, s in enumerate(segments) if i not in arcs}
    candidates = []
    for combo in itertools.product([True, False], repeat=len(arcs)):
        ring = _assemble(segments, arcs, fixed, combo)
        if len(ring) >= 4 and is_simple(ring):
            candidates.append(combo)

    if not candidates:
        # No combination closes cleanly, so the crossing is in the source rather
        # than in the choice of arc: the published vertices themselves cross.
        # Counted and reported at the end rather than dropped, since the shape
        # is still broadly right and a missing CTR would be worse than a rough
        # one. Eight rings in the UK AIP land here.
        UNRESOLVED.append(len(arcs))
        return [_minor_is_clockwise(segments[i]) for i in arcs]

    return list(min(candidates, key=lambda c: _total_sweep(segments, arcs, c)))


def _minor_is_clockwise(segment: ET.Element) -> bool:
    _, _, _, start, end = arc_parameters(segment)
    return ((end - start) % 360) <= 180


def _total_sweep(segments, arcs, combo) -> float:
    total = 0.0
    for i, clockwise in zip(arcs, combo):
        _, _, _, start, end = arc_parameters(segments[i])
        total += (end - start) % 360 if clockwise else (start - end) % 360
    return total


def _assemble(segments, arcs, fixed, combo) -> list[tuple[float, float]]:
    """Build one closed ring, snapping each arc's ends onto its neighbours.

    The published bearings put an arc's endpoints up to ~200 m from the vertex
    they are meant to meet, purely from rounding. Left alone those stubs are
    real self-intersections at every join, which would defeat the simplicity
    test that decides the arc directions in the first place.
    """
    ring: list[tuple[float, float]] = []
    for i, segment in enumerate(segments):
        if i in arcs:
            points = arc_points(segment, combo[arcs.index(i)])
            before = next((fixed[p][-1] for p in range(i - 1, -1, -1) if fixed.get(p)), None)
            after = next((fixed[p][0] for p in range(i + 1, len(segments)) if fixed.get(p)), None)
            if before:
                points[0] = before
            if after:
                points[-1] = after
            ring += points
        else:
            ring += fixed[i]
    if len(ring) >= 3 and ring[0] != ring[-1]:
        ring.append(ring[0])
    return ring


def ring_coordinates(segments: list[ET.Element]) -> list[tuple[float, float]]:
    """One closed ring, in (lat, lon), from a Curve's ordered segments."""
    if len(segments) == 1 and segments[0].tag == GML + "CircleByCenterPoint":
        return circle_points(segments[0])

    arcs = [i for i, s in enumerate(segments) if s.tag == GML + "ArcByCenterPoint"]
    fixed = {i: segment_points(s) for i, s in enumerate(segments) if i not in arcs}
    for i, s in enumerate(segments):
        if s.tag == GML + "CircleByCenterPoint":
            fixed[i] = circle_points(s)
    combo = resolve_arc_directions(segments)
    return _assemble(segments, arcs, fixed, combo)


def signed_area(ring: list[tuple[float, float]]) -> float:
    total = 0.0
    for i in range(len(ring) - 1):
        (lat1, lon1), (lat2, lon2) = ring[i], ring[i + 1]
        total += (lon2 - lon1) * (lat2 + lat1)
    return total / 2


def format_limit(value: str | None, uom: str | None, reference: str | None) -> str | None:
    """A vertical limit as a pilot would write it: FL75, 3500ft, SFC."""
    if value is None:
        return None
    if reference == "SFC":
        return "SFC"
    if uom == "FL":
        return f"FL{value.lstrip('0') or '0'}"
    try:
        feet = f"{int(float(value)):,}"
    except ValueError:
        return f"{value} {uom or ''}".strip()
    return f"{feet}ft" + (f" {reference}" if reference and reference != "MSL" else "")


def _text(parent: ET.Element, tag: str) -> str | None:
    el = parent.find(AIXM + tag)
    return el.text if el is not None and el.text else None


def aerodrome_feature(element: ET.Element) -> dict[str, Any] | None:
    """One GeoJSON point per aerodrome, from its reference point.

    The ARP is a single published point - for most fields the runway midpoint -
    rather than the field boundary, which the AIP does not carry. That is what a
    chart marks anyway, so a point is the honest representation.
    """
    pos = element.find(f"{AIXM}ARP/{AIXM}ElevatedPoint/{GML}pos")
    if pos is None or not pos.text:
        log.warning("no reference point for %s", _text(element, "designator"))
        return None
    lat, lon = (float(v) for v in pos.text.split())

    elevation = element.find(AIXM + "fieldElevation")
    feet = None
    if elevation is not None and elevation.text:
        try:
            feet = round(float(elevation.text))
        except ValueError:
            pass

    return {
        "type": "Feature",
        "geometry": {
            "type": "Point",
            "coordinates": [round(lon, COORD_PRECISION), round(lat, COORD_PRECISION)],
        },
        "properties": {
            # AD aerodrome, AH aerodrome with a heliport, HP heliport only.
            # Collapsed to two, since AH lands on a runway like an AD does.
            "kind": "HP" if _text(element, "type") == "HP" else "AD",
            "icao": _text(element, "locationIndicatorICAO") or _text(element, "designator"),
            "name": _text(element, "name"),
            "elevation": feet,
        },
    }


def extract(path: Path, wanted: tuple[str, ...]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield ("airspace"|"aerodrome", feature) in one pass over the dataset.

    One pass because the source is 69 MB; scanning it twice to pick up points
    that sit alongside the polygons would double the only slow part.
    """
    for _, element in ET.iterparse(str(path), events=("end",)):
        if element.tag == AIXM + "AirportHeliportTimeSlice":
            feature = aerodrome_feature(element)
            if feature is not None:
                yield "aerodrome", feature
            element.clear()
            continue

        if element.tag != AIXM + "AirspaceTimeSlice":
            continue
        kind = _text(element, "type")
        if kind not in wanted:
            element.clear()
            continue

        polygons = []
        for patch in element.iter(GML + "PolygonPatch"):
            for ring_el in patch.findall(f"{GML}exterior/{GML}Ring"):
                segments = [
                    child
                    for member in ring_el.findall(f"{GML}curveMember")
                    for segs in member.iter(GML + "segments")
                    for child in segs
                ]
                if not segments:
                    continue
                ring = ring_coordinates(segments)
                if len(ring) < 4:
                    continue
                # GeoJSON is lon/lat and wants exterior rings counterclockwise.
                if signed_area(ring) > 0:
                    ring = ring[::-1]
                polygons.append(
                    [[round(lon, COORD_PRECISION), round(lat, COORD_PRECISION)] for lat, lon in ring]
                )

        if not polygons:
            log.warning("no geometry for %s %s", kind, _text(element, "name"))
            element.clear()
            continue

        volume = next(element.iter(AIXM + "AirspaceVolume"), None)
        upper = lower = None
        if volume is not None:
            u, ur = volume.find(AIXM + "upperLimit"), volume.find(AIXM + "upperLimitReference")
            low, lr = volume.find(AIXM + "lowerLimit"), volume.find(AIXM + "lowerLimitReference")
            upper = format_limit(
                u.text if u is not None else None,
                u.get("uom") if u is not None else None,
                ur.text if ur is not None else None,
            )
            lower = format_limit(
                low.text if low is not None else None,
                low.get("uom") if low is not None else None,
                lr.text if lr is not None else None,
            )

        classification = element.find(f"{AIXM}class/{AIXM}AirspaceLayerClass/{AIXM}classification")
        yield "airspace", {
            "type": "Feature",
            "geometry": (
                {"type": "Polygon", "coordinates": polygons}
                if len(polygons) == 1
                else {"type": "MultiPolygon", "coordinates": [[p] for p in polygons]}
            ),
            "properties": {
                "kind": kind,
                "name": _text(element, "name"),
                "designator": _text(element, "designator"),
                "class": classification.text if classification is not None else None,
                "lower": lower,
                "upper": upper,
            },
        }
        element.clear()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", type=Path, help="AIXM 5.1 AIP dataset (.xml)")
    parser.add_argument(
        "-o", "--output", type=Path, default=Path("web/static/airspace.geojson")
    )
    parser.add_argument(
        "-a", "--aerodromes", type=Path, default=Path("web/static/aerodromes.geojson")
    )
    parser.add_argument(
        "-t", "--types", nargs="+", default=list(DEFAULT_TYPES),
        help=f"aixm:type values to include (default: {' '.join(DEFAULT_TYPES)})",
    )
    args = parser.parse_args(argv)
    configure_logging()

    if not args.source.exists():
        log.error("no such file: %s", args.source)
        return 1

    airspace: list[dict[str, Any]] = []
    aerodromes: list[dict[str, Any]] = []
    for group, feature in extract(args.source, tuple(args.types)):
        (airspace if group == "airspace" else aerodromes).append(feature)

    if not airspace:
        log.error("no airspace of types %s found", args.types)
        return 1

    for path, features in ((args.output, airspace), (args.aerodromes, aerodromes)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"type": "FeatureCollection", "features": features}, separators=(",", ":"))
        )
        counts: dict[str, int] = {}
        for feature in features:
            kind = feature["properties"]["kind"]
            counts[kind] = counts.get(kind, 0) + 1
        log.info(
            "wrote %s (%.1f KB): %s",
            path,
            path.stat().st_size / 1024,
            ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "nothing",
        )

    if UNRESOLVED:
        log.warning(
            "%d of %d airspace rings self-intersect in the source and were drawn "
            "from their minor arcs; their outlines are approximate",
            len(UNRESOLVED),
            len(airspace),
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
