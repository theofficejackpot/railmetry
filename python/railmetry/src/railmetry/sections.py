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


def thin(coords: list) -> list:
    out = [coords[0]]
    for p in coords[1:-1]:
        if math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) >= THIN_DEG:
            out.append(p)
    out.append(coords[-1])
    return [[round(p[0], 3), round(p[1], 3)] for p in out]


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
        lines[key].append(thin(coords))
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
            cp.write_row((*key, length, statistics.median(c) if c else None, len(c), json.dumps(lines[key]),
                          json.dumps([[*cell, *point] for cell, point in cells[key].items()])))
    conn.commit()
    return len(miles)
