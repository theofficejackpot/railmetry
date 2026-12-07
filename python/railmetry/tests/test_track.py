import httpx
import pytest

from railmetry import trackmatch
from railmetry.sources.narn import NarnLinesLoader


def line(i, owner, sub, lat):
    return (i, owner, None, sub, [[-100.0, lat], [-99.9, lat]])


def test_owner_beats_a_closer_line_and_far_points_are_dropped():
    lines = [line(1, "UP", "OTHER", 40.0005), line(2, "BNSF", "AKRON", 40.002)]
    got = trackmatch.match([("a", 40.0, -99.95, "BNSF"), ("far", 41.0, -99.95, "BNSF")], lines)
    assert set(got) == {"a"}
    same, dist, line_id, owner, _, sub = got["a"]
    assert (same, line_id, owner, sub) == (True, 2, "BNSF", "AKRON") and 200 < dist < 240


def test_csx_code_maps_to_network_owner_and_distance_is_to_the_segment():
    got = trackmatch.match([("a", 40.001, -99.95, "CSX")], [line(7, "CSXT", "X", 40.0)])
    assert got["a"][0] is True and 105 < got["a"][1] < 116   # vertices are 4 km away


def test_narn_loader_pages_by_objectid_and_splits_multilines(conn):
    def handler(request):
        q = dict(request.url.params)
        if not request.url.path.endswith("/query"):
            return httpx.Response(200, json={"editingInfo": {"dataLastEditDate": 1}})
        if not q["where"].endswith("OBJECTID>0"):
            return httpx.Response(200, json={"features": []})
        props = {"OBJECTID": 5, "FRAARCID": 9, "RROWNER1": "UP", "DIVISION": None, "SUBDIV": "ENID",
                 "STATEAB": "OK", "MILES": 1.5}
        geom = {"type": "MultiLineString", "coordinates": [[[-97, 36], [-97, 36.1]], [[-98, 36], [-98, 36.1]]]}
        return httpx.Response(200, json={"features": [{"properties": props, "geometry": geom}]})

    res = NarnLinesLoader().refresh(conn, client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert res.rows == 2
    assert conn.execute("SELECT DISTINCT owner, subdivision FROM clean.narn_lines").fetchone() == ("UP", "ENID")


def test_line_just_inside_the_limit_is_found_far_north():
    # North-south line about 480 m east of the point, across a grid-cell boundary, at high latitudes.
    import math
    for lat in (48.5, 64.5):
        lon = -100.0001
        line_lon = lon + 480 / (111_320 * math.cos(math.radians(lat)))
        lines = [(1, "BNSF", None, "N", [[line_lon, lat - 0.005], [line_lon, lat + 0.005]])]
        got = trackmatch.match([("a", lat, lon, "BNSF")], lines)
        assert 470 < got["a"][1] < 490, lat


def test_multi_part_line_shares_its_miles(conn):
    def handler(request):
        if not request.url.path.endswith("/query"):
            return httpx.Response(200, json={"editingInfo": {"dataLastEditDate": 1}})
        if not dict(request.url.params)["where"].endswith("OBJECTID>0"):
            return httpx.Response(200, json={"features": []})
        props = {"OBJECTID": 5, "FRAARCID": 9, "RROWNER1": "UP", "DIVISION": None, "SUBDIV": "ENID",
                 "STATEAB": "OK", "MILES": 12.0}
        geom = {"type": "MultiLineString", "coordinates": [[[-97, 36], [-97, 36.1]], [[-97, 36.2], [-97, 36.4]]]}
        return httpx.Response(200, json={"features": [{"properties": props, "geometry": geom}]})

    NarnLinesLoader().refresh(conn, client=httpx.Client(transport=httpx.MockTransport(handler)))
    miles = [float(r[0]) for r in conn.execute("SELECT miles FROM clean.narn_lines ORDER BY miles")]
    assert miles == pytest.approx([4.0, 8.0])
