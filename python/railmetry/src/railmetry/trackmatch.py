"""Assign each FRA accident with coordinates to the nearest rail line of the national network.

Only accident points are indexed and the lines are streamed past them, which keeps memory small
without PostGIS. A line owned by the railroad that maintains the track wins over a closer line of
another owner, because yards and junctions put several owners within metres of each other.
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Iterable

import psycopg

from railmetry.sources.base import NotReady

MAX_DIST_M = 500.0
CELL = 0.01                              # degrees, about 1 km north-south
ALIASES = {"CSX": "CSXT", "ATK": "AMTK"}  # FRA reporting codes -> network owner codes


def point_segment_m(lat, lon, a, b) -> float:
    """Distance in metres from a point to segment a-b ([lon, lat]), flat-earth at this latitude."""
    kx, ky = 111_320 * math.cos(math.radians(lat)), 110_540
    ax, ay = (a[0] - lon) * kx, (a[1] - lat) * ky
    bx, by = (b[0] - lon) * kx, (b[1] - lat) * ky
    dx, dy = bx - ax, by - ay
    length = dx * dx + dy * dy
    t = 0.0 if length == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / length))
    return math.hypot(ax + t * dx, ay + t * dy)


def match(points: Iterable[tuple], lines: Iterable[tuple], max_dist: float = MAX_DIST_M) -> dict:
    """points: (key, lat, lon, railroad). lines: (line_id, owner, division, subdivision, coords).

    Returns key -> (owner_matched, distance_m, line_id, owner, division, subdivision).
    """
    index = defaultdict(list)
    for key, lat, lon, rr in points:
        index[(math.floor(lon / CELL), math.floor(lat / CELL))].append((key, lat, lon, ALIASES.get(rr, rr)))
    pad_y = max_dist / 110_540                 # degrees of latitude
    best: dict = {}
    for line_id, owner, division, subdivision, coords in lines:
        for a, b in zip(coords, coords[1:]):
            # A degree of longitude shrinks towards the pole, so the east-west pad depends on latitude.
            pad_x = max_dist / (111_320 * math.cos(math.radians(min(85.0, max(abs(a[1]), abs(b[1])) + pad_y))))
            x0, x1 = math.floor((min(a[0], b[0]) - pad_x) / CELL), math.floor((max(a[0], b[0]) + pad_x) / CELL)
            y0, y1 = math.floor((min(a[1], b[1]) - pad_y) / CELL), math.floor((max(a[1], b[1]) + pad_y) / CELL)
            for x in range(x0, x1 + 1):
                for y in range(y0, y1 + 1):
                    for key, lat, lon, rr in index.get((x, y), ()):
                        d = point_segment_m(lat, lon, a, b)
                        if d > max_dist:
                            continue
                        same = owner is not None and owner == rr
                        cur = best.get(key)
                        # Prefer the right owner, then distance, then a line that names its subdivision.
                        rank = (not same, round(d), subdivision is None)
                        if cur is None or rank < cur[0]:
                            best[key] = (rank, (same, d, line_id, owner, division, subdivision))
    return {k: v[1] for k, v in best.items()}


def run(conn: psycopg.Connection) -> int:
    """Rebuild mart.accident_track. Raises ValueError if either input is not loaded."""
    points, reported = [], {}
    for key, lat, lon, rr, sub in conn.execute(
            """SELECT payload->>'reportkey', public.try_numeric(payload->>'latitude')::float8,
                      public.try_numeric(payload->>'longitude')::float8,
                      coalesce(nullif(payload->>'maintenancerailroadcode',''), payload->>'reportingrailroadcode'),
                      nullif(trim(payload->>'subdivision'), '')
               FROM raw.fra_accidents WHERE public.try_int(payload->>'year') >= 2000"""):
        if lat and lon and 18 < lat < 72 and -180 < lon < -60:
            points.append((key, lat, lon, rr))
            reported[key] = sub
    with conn.cursor(name="narn") as cur:
        cur.itersize = 5000
        cur.execute("""SELECT public.try_int(payload->>'id'), payload->>'owner', nullif(payload->>'division',''),
                              nullif(payload->>'subdiv',''), payload->'coords' FROM raw.narn_lines""")
        found = match(points, cur)
    if not points or not found:
        raise NotReady("no accidents or no rail lines loaded")
    conn.execute("TRUNCATE mart.accident_track")
    with conn.cursor() as cur, cur.copy(
            "COPY mart.accident_track (reportkey,line_id,owner,division,subdivision,dist_m,owner_matched,"
            "reported_subdivision) FROM STDIN") as cp:
        for key, (same, d, line_id, owner, division, subdivision) in found.items():
            cp.write_row((key, line_id, owner, division, subdivision, d, same, reported[key]))
    conn.commit()
    return len(found)
