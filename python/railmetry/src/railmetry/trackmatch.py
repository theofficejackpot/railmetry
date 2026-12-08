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
    if max_dist < 0:
        return {}
    cell = min(CELL, max(0.002, max_dist / 50_000.0))
    inv_cell = 1.0 / cell
    index: dict[tuple[int, int], list[tuple]] = defaultdict(list)
    cos = math.cos
    radians = math.radians
    floor = math.floor
    hypot = math.hypot
    ky = 110_540.0
    for key, lat, lon, rr in points:
        kx = 111_320.0 * cos(radians(lat))
        index[(floor(lon * inv_cell), floor(lat * inv_cell))].append(
            (key, lat, lon, kx, ALIASES.get(rr, rr))
        )
    if not index:
        return {}
    pad_y = max_dist / ky                      # degrees of latitude
    max_dist_sq = max_dist * max_dist
    best: dict = {}
    index_get = index.get
    for line_id, owner, division, subdivision, coords in lines:
        if not coords or len(coords) < 2:
            continue
        sub_is_none = subdivision is None
        line_key = -1 if line_id is None else line_id
        for a, b in zip(coords, coords[1:]):
            a0, a1 = a[0], a[1]
            b0, b1 = b[0], b[1]
            # A degree of longitude shrinks towards the pole, so the east-west pad depends on latitude.
            max_lat = abs(a1) if abs(a1) >= abs(b1) else abs(b1)
            pad_x = max_dist / (111_320.0 * cos(radians(min(85.0, max_lat + pad_y))))
            lo_x = a0 if a0 <= b0 else b0
            hi_x = b0 if a0 <= b0 else a0
            lo_y = a1 if a1 <= b1 else b1
            hi_y = b1 if a1 <= b1 else a1
            x0, x1 = floor((lo_x - pad_x) * inv_cell), floor((hi_x + pad_x) * inv_cell)
            y0, y1 = floor((lo_y - pad_y) * inv_cell), floor((hi_y + pad_y) * inv_cell)
            for x in range(x0, x1 + 1):
                for y in range(y0, y1 + 1):
                    bucket = index_get((x, y))
                    if not bucket:
                        continue
                    for key, lat, lon, kx, rr in bucket:
                        ax, ay = (a0 - lon) * kx, (a1 - lat) * ky
                        bx, by = (b0 - lon) * kx, (b1 - lat) * ky
                        dx, dy = bx - ax, by - ay
                        length = dx * dx + dy * dy
                        if length == 0.0:
                            px, py = ax, ay
                        else:
                            t = -(ax * dx + ay * dy) / length
                            if t <= 0.0:
                                px, py = ax, ay
                            elif t >= 1.0:
                                px, py = bx, by
                            else:
                                px, py = ax + t * dx, ay + t * dy
                        d_sq = px * px + py * py
                        if d_sq > max_dist_sq:
                            continue
                        d = hypot(px, py)
                        same = owner is not None and owner == rr
                        cur = best.get(key)
                        # Prefer the right owner, then integer-metre distance, then named subdivision;
                        # break exact ties deterministically by exact distance and line_id.
                        rank = (not same, round(d), sub_is_none, d, line_key)
                        if cur is None or rank < cur[0]:
                            best[key] = (rank, (same, d, line_id, owner, division, subdivision))
    return {k: v[1] for k, v in best.items()}


def run(conn: psycopg.Connection) -> int:
    """Rebuild mart.accident_track. Raises NotReady if either input is not loaded."""
    points, reported = [], {}
    for key, lat, lon, rr, sub in conn.execute(
            """SELECT DISTINCT ON (reportkey)
                      reportkey,
                      latitude,
                      longitude,
                      coalesce(maint_railroad_code, railroad_code),
                      subdivision
               FROM clean.fra_accidents
               WHERE year >= 2000
                 AND nullif(btrim(reportkey), '') IS NOT NULL
                 AND latitude IS NOT NULL AND longitude IS NOT NULL
               ORDER BY reportkey,
                        total_damage_usd DESC NULLS LAST,
                        maint_railroad_code NULLS LAST,
                        railroad_code NULLS LAST,
                        subdivision NULLS LAST,
                        latitude,
                        longitude"""):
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
