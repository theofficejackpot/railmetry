import httpx

from railkit import trackmatch
from railkit.sources.narn import NarnLinesLoader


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
