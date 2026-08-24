"""Convert AIXM 5.1 airspace and aerodromes into GeoJSON for the map.

Run against an AIP dataset to produce web/static/airspace.geojson and
web/static/aerodromes.geojson:

    ogn-airspace data/EG_AIP_DS_FULL_20260806.xml

The AIP is republished every AIRAC cycle (28 days), so this is a manual step
rather than part of the stack - the boundaries move rarely and the map should
not depend on a 69 MB file being present at runtime.

Arcs are the part worth reading before changing anything; see arc_parameters.
"""

import argparse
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
XLINK = "{http://www.w3.org/1999/xlink}"

# Controlled airspace only. The AIP also carries hundreds of danger, restricted
# and radio-advisory areas, which would bury the traffic the map exists to show.
DEFAULT_TYPES = ("CTA", "CTR", "TMA")

EARTH_RADIUS_NM = 3440.065

# Arc densification step. At the largest radius in the dataset a 2 degree step
# leaves the chord under 5 m from the true arc, which is far below the accuracy
# the source coordinates are published to.
ARC_STEP_DEG = 2.0
MIN_ARC_POINTS = 4

# The units every arc in the UK AIP is published in. Anything else would be
# silently misread as nautical miles and degrees, so it is worth checking.
RADIUS_UOM = "[nmi_i]"
ANGLE_UOM = "deg"

# Five decimal places is about a metre - already finer than the AIP's own
# published accuracy, and it keeps the output a few hundred KB rather than MB.
COORD_PRECISION = 5

# Rings whose published vertices cross themselves. Reported at the end of a run.
SELF_INTERSECTING: list[str] = []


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
    if points:
        return points
    # The UK AIP writes every vertex as a pointProperty, but posList is the
    # commoner GML spelling and costs nothing to accept.
    pos_list = segment.find(GML + "posList")
    if pos_list is not None and pos_list.text:
        values = [float(v) for v in pos_list.text.split()]
        points = list(zip(values[::2], values[1::2]))
    return points


def arc_parameters(segment: ET.Element) -> tuple[float, float, float, float, float]:
    """Centre, radius and start/end bearings of an arc or circle segment.

    Two things about the angles, both checked against the whole UK AIP:

    They are true bearings clockwise from north, not the counterclockwise-from-
    east convention GML nominally specifies. Read as bearings, every one of the
    159 arcs starts within 0.11 nm of the vertex the preceding segment ends on;
    read the GML way they land tens of nautical miles out.

    Their difference is signed, and that sign is the arc's direction - 91 arcs
    run clockwise, 68 counterclockwise. The angles are not normalised to
    [0, 360) for exactly this reason: 15 arcs are published with a negative
    startAngle or an endAngle past 360 so that the difference still comes out
    with the right sign across north. Taking that difference modulo 360 turns
    every counterclockwise arc into its 300-odd degree complement, which is
    what used to wrap the London City CTR most of the way around Heathrow.
    """
    pos = segment.find(f".//{GML}pos")
    lat, lon = (float(v) for v in pos.text.split())
    radius_el = segment.find(GML + "radius")
    radius = float(radius_el.text)
    if radius_el.get("uom") != RADIUS_UOM:
        log.warning(
            "arc radius in %s, expected %s; treating it as nautical miles",
            radius_el.get("uom"), RADIUS_UOM,
        )
    start = segment.find(GML + "startAngle")
    end = segment.find(GML + "endAngle")
    for angle in (start, end):
        if angle is not None and angle.get("uom") not in (None, ANGLE_UOM):
            log.warning("arc angle in %s, expected %s", angle.get("uom"), ANGLE_UOM)
    start_deg = float(start.text) if start is not None else 0.0
    end_deg = float(end.text) if end is not None else 360.0
    return lat, lon, radius, start_deg, end_deg


def arc_points(segment: ET.Element) -> list[tuple[float, float]]:
    """Densify an arc. The sign of endAngle - startAngle gives the direction."""
    lat, lon, radius, start, end = arc_parameters(segment)
    sweep = end - start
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
    """Whether a closed ring is free of self-intersections.

    Reporting only - nothing about the geometry depends on the answer. Eight UK
    rings fail it, each on a sliver of well under two nautical miles' perimeter
    where the published vertices at a segment join do not quite line up.
    """
    edges = len(ring) - 1
    for i in range(edges):
        for j in range(i + 2, edges):
            if i == 0 and j == edges - 1:
                continue
            if _crosses(ring[i], ring[i + 1], ring[j], ring[j + 1]):
                return False
    return True


def segment_coordinates(segment: ET.Element) -> list[tuple[float, float]]:
    """One segment's vertices, whatever kind of segment it is."""
    if segment.tag == GML + "ArcByCenterPoint":
        return arc_points(segment)
    if segment.tag == GML + "CircleByCenterPoint":
        return circle_points(segment)
    return segment_points(segment)


def _snap_joins(segments: list[ET.Element], parts: list[list[tuple[float, float]]]) -> None:
    """Close the gaps where an arc meets its neighbours.

    The published bearings put an arc's endpoints up to 200 m from the vertex
    they are meant to meet, purely from rounding. Straight segments carry
    published coordinates so they win the join; between two arcs the earlier one
    wins, which is arbitrary but consistent. Joins are walked cyclically, so the
    one where the ring closes gets snapped like any other.
    """
    count = len(parts)
    if count < 2:
        return
    is_arc = [segment.tag == GML + "ArcByCenterPoint" for segment in segments]
    for i in range(count):
        j = (i + 1) % count
        if not parts[i] or not parts[j]:
            continue
        if is_arc[i] and not is_arc[j]:
            parts[i][-1] = parts[j][0]
        elif is_arc[j]:
            parts[j][0] = parts[i][-1]


def ring_coordinates(segments: list[ET.Element]) -> list[tuple[float, float]]:
    """One closed ring, in (lat, lon), from a Curve's ordered segments."""
    parts = [segment_coordinates(segment) for segment in segments]
    _snap_joins(segments, parts)
    ring = [point for part in parts for point in part]
    if len(ring) >= 3 and ring[0] != ring[-1]:
        ring.append(ring[0])
    return ring


def signed_area(ring: list[tuple[float, float]]) -> float:
    total = 0.0
    for i in range(len(ring) - 1):
        (lat1, lon1), (lat2, lon2) = ring[i], ring[i + 1]
        total += (lon2 - lon1) * (lat2 + lat1)
    return total / 2


def format_limit(value: str | None, uom: str | None, reference: str | None) -> str | None:
    """A vertical limit as a pilot would write it: FL75, 3,500ft, SFC."""
    if value is None:
        return None
    if uom == "FL":
        return f"FL{value.lstrip('0') or '0'}"
    try:
        feet = int(float(value))
    except ValueError:
        return f"{value} {uom or ''}".strip()
    # Only a zero height above the surface is the surface. The AIP also
    # references non-zero heights to SFC, and those are feet above ground.
    if reference == "SFC" and feet == 0:
        return "SFC"
    return f"{feet:,}ft" + (f" {reference}" if reference and reference != "MSL" else "")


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


def ring_segments(ring_el: ET.Element, label: str) -> list[ET.Element] | None:
    """A ring's curve segments in order, or None if the ring cannot be read."""
    segments = []
    for member in ring_el.findall(f"{GML}curveMember"):
        if member.get(XLINK + "href"):
            # A shared boundary held elsewhere in the document. Nothing in the
            # UK AIP uses one; dropping it silently would leave a ring short of
            # a whole side, so refuse the feature instead.
            log.error("%s: curveMember is an xlink to %s", label, member.get(XLINK + "href"))
            return None
        found = [child for segs in member.iter(GML + "segments") for child in segs]
        if not found:
            log.error("%s: curveMember carries no segments", label)
            return None
        segments += found
    return segments


def _ring_coordinates_wound(ring_el: ET.Element, label: str, hole: bool) -> list[list[float]] | None:
    """One ring as rounded lon/lat pairs, wound the way GeoJSON wants it."""
    segments = ring_segments(ring_el, label)
    if segments is None:
        return None
    ring = ring_coordinates(segments)
    if len(ring) < 4:
        return None
    if not is_simple(ring):
        SELF_INTERSECTING.append(label)
    # GeoJSON wants exterior rings counterclockwise and holes clockwise.
    if (signed_area(ring) > 0) != hole:
        ring = ring[::-1]
    return [[round(lon, COORD_PRECISION), round(lat, COORD_PRECISION)] for lat, lon in ring]


def volume_polygons(volume: ET.Element, label: str) -> list[list[list[list[float]]]]:
    """Every polygon of one airspace volume, exterior ring first, then holes."""
    polygons = []
    for patch in volume.iter(GML + "PolygonPatch"):
        ring_el = patch.find(f"{GML}exterior/{GML}Ring")
        if ring_el is None:
            continue
        exterior = _ring_coordinates_wound(ring_el, label, hole=False)
        if exterior is None:
            continue
        holes = []
        for ring_el in patch.findall(f"{GML}interior/{GML}Ring"):
            hole = _ring_coordinates_wound(ring_el, label, hole=True)
            if hole is not None:
                holes.append(hole)
        polygons.append([exterior, *holes])
    return polygons


def volume_limits(volume: ET.Element) -> tuple[str | None, str | None]:
    """A volume's lower and upper limits, formatted for the map popup."""
    limits = []
    for name, reference in (("lowerLimit", "lowerLimitReference"), ("upperLimit", "upperLimitReference")):
        value = volume.find(AIXM + name)
        ref = volume.find(AIXM + reference)
        limits.append(
            format_limit(
                value.text if value is not None else None,
                value.get("uom") if value is not None else None,
                ref.text if ref is not None else None,
            )
        )
    return limits[0], limits[1]



def extract(path: Path, wanted: tuple[str, ...]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield ("airspace"|"aerodrome", feature) in one pass over the dataset.

    One pass because the source is 69 MB; scanning it twice to pick up points
    that sit alongside the polygons would double the only slow part.
    """
    SELF_INTERSECTING.clear()
    for _, element in ET.iterparse(str(path), events=("end",)):
        if element.tag == AIXM + "AirportHeliportTimeSlice":
            if _text(element, "interpretation") == "BASELINE":
                feature = aerodrome_feature(element)
                if feature is not None:
                    yield "aerodrome", feature
            element.clear()
            continue

        if element.tag != AIXM + "AirspaceTimeSlice":
            continue
        kind = _text(element, "type")
        # A dataset can carry corrections and temporary deltas alongside the
        # baseline picture; only the baseline describes the airspace as flown.
        if kind not in wanted or _text(element, "interpretation") != "BASELINE":
            element.clear()
            continue

        designator = _text(element, "designator")
        name = _text(element, "name")
        label = designator or name or "unnamed airspace"
        classification = element.find(f"{AIXM}class/{AIXM}AirspaceLayerClass/{AIXM}classification")

        # One feature per volume: a volume owns both its geometry and its
        # vertical limits, so pairing the two anywhere else risks labelling one
        # volume's outline with another's ceiling.
        found = False
        for volume in element.iter(AIXM + "AirspaceVolume"):
            polygons = volume_polygons(volume, label)
            if not polygons:
                continue
            found = True
            lower, upper = volume_limits(volume)
            yield "airspace", {
                "type": "Feature",
                "geometry": (
                    {"type": "Polygon", "coordinates": polygons[0]}
                    if len(polygons) == 1
                    else {"type": "MultiPolygon", "coordinates": polygons}
                ),
                "properties": {
                    "kind": kind,
                    "name": name,
                    "designator": designator,
                    "class": classification.text if classification is not None else None,
                    "lower": lower,
                    "upper": upper,
                },
            }
        if not found:
            log.warning("no geometry for %s %s", kind, label)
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

    if SELF_INTERSECTING:
        log.warning(
            "%d of %d airspace rings self-intersect as published: %s",
            len(SELF_INTERSECTING),
            len(airspace),
            " ".join(sorted(set(SELF_INTERSECTING))),
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
