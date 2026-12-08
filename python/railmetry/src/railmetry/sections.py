"""Build mart.subdivision: each named subdivision's shape, weather cells and typical train count.

Traffic is the median of day plus night through trains recorded at the subdivision's road crossings.
It is a typical level from the crossing inventory, not live train positions (none are public).
"""
from __future__ import annotations

import json
import math
import statistics
from collections import defaultdict

import psycopg

from railmetry.sources.base import NotReady

from railmetry import trackmatch

RAILROADS = ("BNSF", "UP", "CSXT", "NS")
CROSSING_MAX_M = 100.0
THIN_DEG = 0.02                          # drop vertices closer than about 2 km to the last one kept
DP_EPS_DEG = 0.01                        # Douglas-Peucker tolerance (~1 km) after stitching arcs


def thin(coords: list) -> list:
    if len(coords) < 2:
        return [[round(p[0], 3), round(p[1], 3)] for p in coords]
    out = [coords[0]]
    for p in coords[1:-1]:
        if math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) >= THIN_DEG:
            out.append(p)
    out.append(coords[-1])
    return [[round(p[0], 3), round(p[1], 3)] for p in out]


def _dp_simplify(pts: list[list[float]], eps: float = DP_EPS_DEG) -> list[list[float]]:
    """Iterative Douglas-Peucker polyline simplification preserving endpoints."""
    if len(pts) <= 2:
        return [[round(p[0], 3), round(p[1], 3)] for p in pts]
    eps_sq = eps * eps
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        lo, hi = stack.pop()
        if hi - lo <= 1:
            continue
        ax, ay = pts[lo][0], pts[lo][1]
        bx, by = pts[hi][0], pts[hi][1]
        dx, dy = bx - ax, by - ay
        seg_sq = dx * dx + dy * dy
        max_d_sq = -1.0
        max_i = -1
        for i in range(lo + 1, hi):
            px, py = pts[i][0] - ax, pts[i][1] - ay
            if seg_sq == 0.0:
                d_sq = px * px + py * py
            else:
                t = max(0.0, min(1.0, (px * dx + py * dy) / seg_sq))
                rx, ry = px - t * dx, py - t * dy
                d_sq = rx * rx + ry * ry
            if d_sq > max_d_sq:
                max_d_sq = d_sq
                max_i = i
        if max_d_sq > eps_sq and max_i > 0:
            keep[max_i] = True
            stack.append((lo, max_i))
            stack.append((max_i, hi))
    return [[round(pts[i][0], 3), round(pts[i][1], 3)] for i, k in enumerate(keep) if k]


def stitch_and_simplify(arcs: list[list[list[float]]], eps: float = DP_EPS_DEG) -> list[list[list[float]]]:
    """Stitch contiguous NARN arcs sharing endpoints into continuous chains, then simplify."""
    segs = [list(a) for a in arcs if len(a) >= 2]
    if not segs:
        return []
    def _pt_key(p):
        return (round(p[0], 4), round(p[1], 4))

    adj: dict[tuple[float, float], list[int]] = defaultdict(list)
    for i, s in enumerate(segs):
        adj[_pt_key(s[0])].append(i)
        adj[_pt_key(s[-1])].append(i)

    used = [False] * len(segs)
    chains: list[list[list[float]]] = []

    def _extend_end(chain: list[list[float]]) -> None:
        while True:
            key = _pt_key(chain[-1])
            cands = [j for j in adj[key] if not used[j]]
            if not cands:
                break
            j = cands[0]
            used[j] = True
            s = segs[j]
            if _pt_key(s[0]) == key:
                chain.extend(s[1:])
            else:
                chain.extend(reversed(s[:-1]))

    # Start chains from degree != 2 endpoints first to maximize chain length.
    order = sorted(
        range(len(segs)),
        key=lambda i: (len(adj[_pt_key(segs[i][0])]) == 2 and len(adj[_pt_key(segs[i][-1])]) == 2, i),
    )
    for i in order:
        if used[i]:
            continue
        used[i] = True
        chain = list(segs[i])
        _extend_end(chain)
        chain.reverse()
        _extend_end(chain)
        chain.reverse()
        simplified = _dp_simplify(chain, eps=eps)
        if len(simplified) == 2 and simplified[0] == simplified[1]:
            continue
        chains.append(simplified)
    return chains


def build(conn: psycopg.Connection) -> int:
    """Rebuild mart.subdivision. Raises ValueError if the network is not loaded."""
    miles: dict = defaultdict(float)
    lines: dict = defaultdict(list)
    cells: dict = defaultdict(dict)
    network = []
    for line_id, owner, subdivision, length, coords in conn.execute(
            """SELECT public.try_int(payload->>'id'), payload->>'owner', nullif(payload->>'subdiv',''),
                      public.try_numeric(payload->>'miles')::float8, payload->'coords'
               FROM raw.narn_lines WHERE payload->>'owner' = ANY(%s)""", (list(RAILROADS),)):
        network.append((line_id, owner, None, subdivision, coords))
        if subdivision is None:
            continue
        key = (owner, subdivision)
        miles[key] += length or 0
        if coords:
            if len(coords) >= 2:
                lines[key].append(coords)
            for lon, lat in coords:
                cells[key].setdefault((math.floor(lat), math.floor(lon)), (round(lat, 4), round(lon, 4)))
    if not miles:
        raise NotReady("rail network not loaded")
    crossings = conn.execute(
        """SELECT crossing_id, latitude, longitude, railroad_code,
                  (coalesce(day_thru_trains,0) + coalesce(night_thru_trains,0))::float8
           FROM clean.fra_crossing_inventory
           WHERE is_open AND latitude IS NOT NULL AND longitude IS NOT NULL
             AND (day_thru_trains IS NOT NULL OR night_thru_trains IS NOT NULL)""").fetchall()
    trains = {c[0]: c[4] for c in crossings}
    found = trackmatch.match([c[:4] for c in crossings], network, max_dist=CROSSING_MAX_M)
    counts: dict = defaultdict(list)
    for crossing_id, (same_owner, _, _, owner, _, subdivision) in found.items():
        if same_owner and subdivision:
            counts[(owner, subdivision)].append(trains[crossing_id])
    conn.execute("TRUNCATE mart.subdivision")
    with conn.cursor() as cur, cur.copy(
            "COPY mart.subdivision (owner,subdivision,miles,trains_per_day,crossings,lines,cells) FROM STDIN") as cp:
        for key, length in miles.items():
            c = counts.get(key, [])
            stitched = stitch_and_simplify(lines[key])
            cp.write_row((*key, length, statistics.median(c) if c else None, len(c), json.dumps(stitched),
                          json.dumps([[*cell, *point] for cell, point in cells[key].items()])))
    conn.commit()
    return len(miles)
