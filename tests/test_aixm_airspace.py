"""Pin the AIXM arc conventions the airspace converter depends on.

The geometry here is easy to get wrong in ways that still look like airspace.
An arc is published as a centre, a radius and two angles, and every one of the
three has a convention that is not the obvious reading: the angles are true
bearings rather than GML's counterclockwise-from-east, their difference is
signed rather than taken modulo 360, and that sign is the only thing saying
which of the two possible arcs joins the endpoints. Reading the difference
modulo 360 turns every counterclockwise arc into its ~320 degree complement,
which is what once wrapped the London City CTR most of the way around Heathrow
and is what test_london_city_ctr_takes_the_minor_arc exists to catch.

The fixture holds six real airspaces and two aerodromes lifted from the
2026-08-06 AIRAC, so the expected numbers below are the published ones.
"""

import math
from pathlib import Path

import pytest

from ogn_utilities.aixm_airspace import (
    EARTH_RADIUS_NM,
    destination,
    extract,
    format_limit,
    is_simple,
    signed_area,
)

FIXTURE = Path(__file__).parent / "fixtures" / "aixm_sample.xml"

# Published centres and radii, from the fixture's ArcByCenterPoint segments.
HEATHROW = (51.47000, -0.45361)
LONDON_CITY = (51.5052306, 0.0551778)
BRISTOL = (51.38267, -2.71909)


@pytest.fixture(scope="module")
def airspace() -> dict[str, dict]:
    return {
        feature["properties"]["designator"]: feature
        for group, feature in extract(FIXTURE, ("CTA", "CTR", "TMA"))
        if group == "airspace"
    }


@pytest.fixture(scope="module")
def aerodromes() -> dict[str, dict]:
    return {
        feature["properties"]["icao"]: feature
        for group, feature in extract(FIXTURE, ("CTA", "CTR", "TMA"))
        if group == "aerodrome"
    }


def exterior(feature: dict) -> list[list[float]]:
    return feature["geometry"]["coordinates"][0]


def nm_between(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Flat-earth distance in nautical miles - fine over a single CTR."""
    return math.hypot((lon2 - lon1) * math.cos(math.radians(lat1)) * 60, (lat2 - lat1) * 60)


def area_nm2(ring: list[list[float]]) -> float:
    scale = math.cos(math.radians(sum(p[1] for p in ring) / len(ring))) * 60
    points = [(lon * scale, lat * 60) for lon, lat in ring]
    return abs(
        sum(
            points[i][0] * points[i + 1][1] - points[i + 1][0] * points[i][1]
            for i in range(len(points) - 1)
        )
        / 2
    )


def nearest_vertex_nm(ring: list[list[float]], lat: float, lon: float) -> float:
    return min(nm_between(lat, lon, p[1], p[0]) for p in ring)


class TestArcDirection:
    def test_london_city_ctr_takes_the_minor_arc(self, airspace):
        """The regression: a 40 degree arc, not its 320 degree complement.

        EGLC001's western boundary is an arc of 12 nm around Heathrow published
        as startAngle=97.22 endAngle=56.74 - a difference of -40.5 degrees, so
        counterclockwise. Taken modulo 360 it becomes +319.5 and the ring wraps
        the whole Heathrow circle, ballooning a 95 nm2 control zone to 547.
        """
        ring = exterior(airspace["EGLC001"])
        assert len(ring) == 79
        assert area_nm2(ring) == pytest.approx(95.3, abs=1.0)

        # The giveaway is how far west the ring reaches. The real zone stops
        # just past Brent Reservoir; the major arc ran out to White Waltham.
        assert min(lon for lon, _ in ring) > -0.20

        # Both endpoints sit on the 12 nm circle, but nothing in between goes
        # round the far side of Heathrow.
        for bearing in (180, 270, 315):
            away = destination(*HEATHROW, bearing, 12.0)
            assert nearest_vertex_nm(ring, *away) > 5.0

    def test_negative_end_angle_keeps_its_sign(self, airspace):
        """EGGD002's semicircle is published 176.44 -> -3.56.

        The negative angle is deliberate: it makes the difference -180 rather
        than +180, and for a semicircle the sign is the only thing separating
        the eastern half of the circle from the western one. Normalising the
        angles into [0, 360) would silently pick the wrong half.
        """
        ring = exterior(airspace["EGGD002"])
        east = destination(*BRISTOL, 90, 5.0)
        west = destination(*BRISTOL, 270, 5.0)
        assert nearest_vertex_nm(ring, *east) < 0.1
        assert nearest_vertex_nm(ring, *west) > 5.0

    def test_annular_sector_keeps_both_directions(self, airspace):
        """EGLC002 is a band between two concentric arcs around London City.

        Its inner and outer arcs sweep opposite ways, so any rule that forces a
        single direction for every arc collapses the band.
        """
        ring = exterior(airspace["EGLC002"])
        radii = [nm_between(*LONDON_CITY, lat, lon) for lon, lat in ring]
        assert sum(1 for r in radii if abs(r - 5.0) < 0.1) > 20
        assert sum(1 for r in radii if abs(r - 6.5) < 0.1) > 20
        assert area_nm2(ring) == pytest.approx(39.1, abs=1.0)

    def test_london_ctr_is_unaffected(self, airspace):
        """EGLL001 was already right and must stay right.

        Two clockwise arcs of 12 nm around Heathrow joined by a flat southern
        edge - the shape on the VFR chart.
        """
        ring = exterior(airspace["EGLL001"])
        assert area_nm2(ring) == pytest.approx(351.4, abs=1.0)
        assert min(lat for _, lat in ring) == pytest.approx(51.33694, abs=1e-4)

    def test_full_circle(self, airspace):
        """A CircleByCenterPoint has no angles at all: 360 degrees at 2 per step."""
        ring = exterior(airspace["EGPH001"])
        assert len(ring) == 181
        assert ring[0] == ring[-1]


class TestRings:
    def test_every_ring_is_closed_and_counterclockwise(self, airspace):
        for designator, feature in airspace.items():
            ring = exterior(feature)
            assert ring[0] == ring[-1], designator
            # signed_area is the trapezoid form, so counterclockwise reads <= 0.
            assert signed_area([(lat, lon) for lon, lat in ring]) <= 0, designator

    def test_fixture_rings_do_not_self_intersect(self, airspace):
        """EGGD002 is one of eight UK rings that cross as published.

        The crossing is a sliver of under two nautical miles' perimeter where
        the vertices at a segment join do not quite line up, and it is in the
        source rather than in our reading of it - no assignment of arc
        directions removes it. It is reported, not silently reshaped.
        """
        crossing = {
            designator
            for designator, feature in airspace.items()
            if not is_simple([(lat, lon) for lon, lat in exterior(feature)])
        }
        assert crossing == {"EGGD002"}


class TestProperties:
    def test_vertical_limits(self, airspace):
        assert airspace["EGLC001"]["properties"]["lower"] == "SFC"
        assert airspace["EGLC001"]["properties"]["upper"] == "2,500ft"
        assert airspace["EGPH001"]["properties"]["upper"] == "6,000ft"
        assert airspace["EGBLFST001"]["properties"]["upper"] == "FL105"

    def test_a_height_above_the_surface_is_not_the_surface(self, airspace):
        """Belfast TMA 1 starts at 700 ft agl, which is not SFC."""
        assert airspace["EGBLFST001"]["properties"]["lower"] == "700ft SFC"

    @pytest.mark.parametrize(
        "value,uom,reference,expected",
        [
            ("195", "FL", "STD", "FL195"),
            ("075", "FL", "STD", "FL75"),
            ("2500", "FT", "MSL", "2,500ft"),
            ("0", "FT", "SFC", "SFC"),
            ("700", "FT", "SFC", "700ft SFC"),
            ("1500", "FT", "AGL", "1,500ft AGL"),
            (None, "FT", "MSL", None),
        ],
    )
    def test_format_limit(self, value, uom, reference, expected):
        assert format_limit(value, uom, reference) == expected

    def test_classification_and_kind(self, airspace):
        assert airspace["EGLC001"]["properties"]["class"] == "D"
        assert airspace["EGLC001"]["properties"]["kind"] == "CTR"
        assert airspace["EGBLFST001"]["properties"]["kind"] == "TMA"

    def test_type_filter(self):
        only_ctr = {
            feature["properties"]["designator"]
            for group, feature in extract(FIXTURE, ("CTR",))
            if group == "airspace"
        }
        assert only_ctr == {"EGLL001", "EGLC001", "EGPH001"}


class TestAerodromes:
    def test_reference_points(self, aerodromes):
        lon, lat = aerodromes["EGLL"]["geometry"]["coordinates"]
        assert (lat, lon) == pytest.approx((51.47758, -0.46135), abs=1e-5)
        assert aerodromes["EGLL"]["properties"]["elevation"] == 83
        assert aerodromes["EGLL"]["properties"]["kind"] == "AD"


class TestGeodesy:
    """destination() is a spherical direct geodesic; check it against the sphere.

    Hand-rounded expectations are not worth much here - "10 nm is a sixth of a
    degree" is off by 40 m at this radius - so these compare against haversine
    and against the exact angular offset instead.
    """

    def haversine_nm(self, lat1, lon1, lat2, lon2):
        p1, p2 = math.radians(lat1), math.radians(lat2)
        dp, dl = p2 - p1, math.radians(lon2 - lon1)
        a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
        return 2 * EARTH_RADIUS_NM * math.asin(math.sqrt(a))

    def test_due_north_moves_only_latitude(self):
        lat, lon = destination(*HEATHROW, 0, 10.0)
        offset = math.degrees(10.0 / EARTH_RADIUS_NM)
        assert lon == pytest.approx(HEATHROW[1], abs=1e-9)
        assert lat == pytest.approx(HEATHROW[0] + offset, abs=1e-9)

    def test_due_south_mirrors_due_north(self):
        north = destination(*HEATHROW, 0, 10.0)
        south = destination(*HEATHROW, 180, 10.0)
        assert south[0] == pytest.approx(2 * HEATHROW[0] - north[0], abs=1e-9)
        assert south[1] == pytest.approx(HEATHROW[1], abs=1e-9)

    def test_due_east_moves_mostly_longitude(self):
        lat, lon = destination(*HEATHROW, 90, 10.0)
        assert lon > HEATHROW[1]
        # A great circle heading east from 51N curves poleward, but barely.
        assert lat == pytest.approx(HEATHROW[0], abs=1e-3)

    @pytest.mark.parametrize("bearing", [0, 42, 90, 175, 270, 359])
    @pytest.mark.parametrize("distance", [0.5, 7.5, 30.0])
    def test_distance_is_preserved(self, bearing, distance):
        lat, lon = destination(*HEATHROW, bearing, distance)
        assert self.haversine_nm(*HEATHROW, lat, lon) == pytest.approx(distance, rel=1e-9)

    def test_signed_area_sign_follows_winding(self):
        square = [(0.0, 0.0), (0.0, 1.0), (1.0, 1.0), (1.0, 0.0), (0.0, 0.0)]
        assert signed_area(square) < 0                      # counterclockwise
        assert signed_area(square[::-1]) > 0                # clockwise
        assert signed_area(square) == -signed_area(square[::-1])


NS = (
    'xmlns:aixm="http://www.aixm.aero/schema/5.1" '
    'xmlns:gml="http://www.opengis.net/gml/3.2" '
    'xmlns:message="http://www.aixm.aero/schema/5.1/message" '
    'xmlns:xlink="http://www.w3.org/1999/xlink"'
)


def square(*corners: tuple[float, float]) -> str:
    points = "".join(
        f"<gml:pointProperty><gml:Point><gml:pos>{lat} {lon}</gml:pos>"
        f"</gml:Point></gml:pointProperty>"
        for lat, lon in corners
    )
    return f"<gml:GeodesicString>{points}</gml:GeodesicString>"


def document(tmp_path: Path, *, exterior_xml: str, interior_xml: str = "", interpretation: str = "BASELINE") -> Path:
    """A one-airspace AIXM document, for the paths the UK AIP does not exercise."""
    interior = (
        f"<gml:interior><gml:Ring><gml:curveMember><gml:Curve>"
        f"<gml:segments>{interior_xml}</gml:segments></gml:Curve></gml:curveMember>"
        f"</gml:Ring></gml:interior>"
        if interior_xml
        else ""
    )
    path = tmp_path / "one.xml"
    path.write_text(
        f'<?xml version="1.0" encoding="UTF-8"?><message:AIXMBasicMessage {NS}>'
        f"<message:hasMember><aixm:Airspace><aixm:timeSlice><aixm:AirspaceTimeSlice>"
        f"<aixm:interpretation>{interpretation}</aixm:interpretation>"
        f"<aixm:type>CTR</aixm:type><aixm:designator>EGXX001</aixm:designator>"
        f"<aixm:name>TEST CTR</aixm:name>"
        f"<aixm:geometryComponent><aixm:AirspaceGeometryComponent>"
        f"<aixm:theAirspaceVolume><aixm:AirspaceVolume>"
        f'<aixm:upperLimit uom="FT">2500</aixm:upperLimit>'
        f"<aixm:upperLimitReference>MSL</aixm:upperLimitReference>"
        f'<aixm:lowerLimit uom="FT">0</aixm:lowerLimit>'
        f"<aixm:lowerLimitReference>SFC</aixm:lowerLimitReference>"
        f"<aixm:horizontalProjection><aixm:Surface><gml:patches><gml:PolygonPatch>"
        f"<gml:exterior><gml:Ring><gml:curveMember><gml:Curve><gml:segments>"
        f"{exterior_xml}"
        f"</gml:segments></gml:Curve></gml:curveMember></gml:Ring></gml:exterior>"
        f"{interior}"
        f"</gml:PolygonPatch></gml:patches></aixm:Surface></aixm:horizontalProjection>"
        f"</aixm:AirspaceVolume></aixm:theAirspaceVolume>"
        f"</aixm:AirspaceGeometryComponent></aixm:geometryComponent>"
        f"</aixm:AirspaceTimeSlice></aixm:timeSlice></aixm:Airspace></message:hasMember>"
        f"</message:AIXMBasicMessage>",
        encoding="utf-8",
    )
    return path


def features(path: Path) -> list[dict]:
    return [feature for group, feature in extract(path, ("CTR",)) if group == "airspace"]


OUTER = square((51.0, -1.0), (51.0, 0.0), (52.0, 0.0), (52.0, -1.0), (51.0, -1.0))


class TestPathsTheUKAIPDoesNotUse:
    """Guards for AIXM this AIRAC happens not to contain.

    None of these fire against the UK dataset, which is exactly why they are
    worth pinning: a future AIRAC that introduces one should either be handled
    or refused, never silently turned into a wrong shape.
    """

    def test_interior_ring_becomes_a_hole(self, tmp_path):
        hole = square((51.2, -0.8), (51.2, -0.6), (51.4, -0.6), (51.4, -0.8), (51.2, -0.8))
        polygon = features(document(tmp_path, exterior_xml=OUTER, interior_xml=hole))[0]
        rings = polygon["geometry"]["coordinates"]
        assert len(rings) == 2
        # GeoJSON wants the exterior counterclockwise and holes clockwise.
        assert signed_area([(lat, lon) for lon, lat in rings[0]]) <= 0
        assert signed_area([(lat, lon) for lon, lat in rings[1]]) > 0

    def test_pos_list_is_read(self, tmp_path):
        pos_list = (
            "<gml:LineStringSegment><gml:posList>"
            "51.0 -1.0 51.0 0.0 52.0 0.0 52.0 -1.0 51.0 -1.0"
            "</gml:posList></gml:LineStringSegment>"
        )
        ring = features(document(tmp_path, exterior_xml=pos_list))[0]["geometry"]["coordinates"][0]
        assert len(ring) == 5
        assert ring[0] == ring[-1]

    def test_xlinked_boundary_is_refused_not_half_drawn(self, tmp_path, caplog):
        """A shared border held elsewhere would leave the ring missing a side."""
        path = document(tmp_path, exterior_xml=OUTER)
        path.write_text(
            path.read_text().replace(
                "<gml:curveMember><gml:Curve>",
                '<gml:curveMember xlink:href="#id42"/><gml:curveMember><gml:Curve>',
                1,
            )
        )
        assert features(path) == []
        assert "xlink" in caplog.text

    def test_non_baseline_time_slices_are_skipped(self, tmp_path):
        assert features(document(tmp_path, exterior_xml=OUTER, interpretation="TEMPDELTA")) == []
        assert len(features(document(tmp_path, exterior_xml=OUTER))) == 1
