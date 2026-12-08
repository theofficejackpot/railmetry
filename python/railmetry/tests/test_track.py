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


def test_trackmatch_deterministic_ties_and_run_guards(conn):
    import json
    from railmetry import sections

    # Order-independent tie breaking when two lines round to the same integer metre (10 m)
    l_far = (1, "UP", None, "SUB_FAR", [[-100.0, 40.0 + 10.4 / 110_540], [-99.9, 40.0 + 10.4 / 110_540]])
    l_near = (2, "UP", None, "SUB_NEAR", [[-100.0, 40.0 + 9.6 / 110_540], [-99.9, 40.0 + 9.6 / 110_540]])
    g1 = trackmatch.match([("p", 40.0, -99.95, "UP")], [l_far, l_near])
    g2 = trackmatch.match([("p", 40.0, -99.95, "UP")], [l_near, l_far])
    assert g1["p"][5] == "SUB_NEAR" and g2["p"][5] == "SUB_NEAR"

    # sections.thin & stitch_and_simplify degenerate & stitching checks
    assert sections.thin([]) == []
    assert sections.thin([[1.0, 2.0]]) == [[1.0, 2.0]]
    stitched = sections.stitch_and_simplify([[[-97.0, 36.0], [-97.1, 36.0]], [[-97.1, 36.0], [-97.2, 36.0]]])
    assert len(stitched) == 1 and stitched[0][0] == [-97.0, 36.0] and stitched[0][-1] == [-97.2, 36.0]

    # trackmatch.run(conn): honors year>=2000, filters (0,0) coords & NULL reportkey, prefers maintenancerailroadcode
    conn.execute(
        "INSERT INTO raw.narn_lines (payload) VALUES (%s), (%s)",
        (
            json.dumps({"id": 10, "owner": "BNSF", "subdiv": "MAINT_SUB", "miles": 5, "coords": [[-100.0, 40.001], [-99.9, 40.001]]}),
            json.dumps({"id": 11, "owner": "UP", "subdiv": "REP_SUB", "miles": 5, "coords": [[-100.0, 40.0002], [-99.9, 40.0002]]}),
        ),
    )
    accs = [
        {"reportkey": "GOOD", "year": "2022", "latitude": "40.0", "longitude": "-99.95",
         "reportingrailroadcode": "UP", "maintenancerailroadcode": "BNSF", "subdivision": "ORIG"},
        {"reportkey": "ZERO", "year": "2022", "latitude": "0", "longitude": "0", "reportingrailroadcode": "UP"},
        {"reportkey": "OLD", "year": "1998", "latitude": "40.0", "longitude": "-99.95", "reportingrailroadcode": "UP"},
        {"year": "2022", "latitude": "40.0", "longitude": "-99.95", "reportingrailroadcode": "UP"},
    ]
    for a in accs:
        conn.execute("INSERT INTO raw.fra_accidents (payload) VALUES (%s)", (json.dumps(a),))
    conn.execute("REFRESH MATERIALIZED VIEW clean.fra_accidents")
    conn.commit()
    assert trackmatch.run(conn) == 1
    row = conn.execute("SELECT reportkey, owner, subdivision, owner_matched FROM mart.accident_track").fetchone()
    assert row == ("GOOD", "BNSF", "MAINT_SUB", True)


def test_stitch_and_simplify_geometries_and_trackmatch_negative_dist():
    from railmetry import sections

    # Negative max_dist returns empty without crashing
    assert trackmatch.match([("a", 40.0, -99.95, "BNSF")], [line(1, "BNSF", "S", 40.0)], max_dist=-5.0) == {}

    # Reversed arc orientation + backward extension:
    # First arc starts at degree-2 (-97.1) and ends at degree-1 (-97.0), so forward extension
    # stops immediately and the remaining two arcs MUST be stitched via backward extension.
    arcs_rev = [
        [[-97.1, 36.0], [-97.0, 36.0]],          # starts at deg-2, ends at deg-1 -> forces backward extension
        [[-97.1, 36.0], [-97.2, 36.0]],          # reversed relative to backward direction
        [[-97.3, 36.0], [-97.2, 36.0]],          # forward relative to backward direction
    ]
    stitched = sections.stitch_and_simplify(arcs_rev, eps=0.01)
    assert stitched == [[[-97.3, 36.0], [-97.0, 36.0]]]

    # DP corner preservation: collinear midpoint dropped, sharp corner (> eps) kept
    l_shape = [
        [[-97.0, 36.0], [-97.5, 36.0], [-98.0, 36.0]],
        [[-98.0, 36.0], [-98.0, 36.5], [-98.0, 37.0]],
    ]
    l_out = sections.stitch_and_simplify(l_shape, eps=0.01)
    assert l_out == [[[-97.0, 36.0], [-98.0, 36.0], [-98.0, 37.0]]]

    # Closed loop preserves corners and remains closed
    square = [
        [[-97.0, 36.0], [-97.5, 36.0]],
        [[-97.5, 36.0], [-97.5, 36.5]],
        [[-97.5, 36.5], [-97.0, 36.5]],
        [[-97.0, 36.5], [-97.0, 36.0]],
    ]
    sq_out = sections.stitch_and_simplify(square, eps=0.01)
    assert len(sq_out) == 1
    assert sq_out[0][0] == sq_out[0][-1]
    assert len(sq_out[0]) == 5

    # Degree-3 junction produces two clean chains without dropping the branch
    t_junc = [
        [[-97.0, 36.0], [-97.5, 36.0]],
        [[-97.5, 36.0], [-98.0, 36.0]],
        [[-97.5, 36.0], [-97.5, 36.5]],
    ]
    t_out = sections.stitch_and_simplify(t_junc, eps=0.01)
    assert len(t_out) == 2

    # Degenerate tiny loop smaller than DP epsilon collapses to 2 identical points and is dropped
    tiny_loop = [
        [[-97.0, 36.0], [-97.002, 36.0]],
        [[-97.002, 36.0], [-97.001, 36.002]],
        [[-97.001, 36.002], [-97.0, 36.0]],
    ]
    assert sections.stitch_and_simplify(tiny_loop, eps=0.01) == []


def test_sections_build_handles_null_coords(conn):
    import json
    from railmetry import sections

    conn.execute(
        "INSERT INTO raw.narn_lines (payload) VALUES (%s), (%s)",
        (
            json.dumps({"id": 1, "owner": "BNSF", "subdiv": "NULL_SUB", "miles": 2.0, "coords": None}),
            json.dumps({"id": 2, "owner": "BNSF", "subdiv": "NULL_SUB", "miles": 3.0, "coords": [[-100.0, 40.0], [-99.9, 40.0]]}),
        ),
    )
    conn.commit()
    assert sections.build(conn) == 1
    miles, lines_json = conn.execute(
        "SELECT miles, lines FROM mart.subdivision WHERE owner='BNSF' AND subdivision='NULL_SUB'"
    ).fetchone()
    assert float(miles) == pytest.approx(5.0)
    assert len(lines_json) == 1
