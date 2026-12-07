"""BTS NTAD North American Rail Network lines (US only) from the public ArcGIS feature service."""
from __future__ import annotations

import math
from typing import Iterator

from railmetry.sources.base import Loader, SchemaDrift

BASE = ("https://services.arcgis.com/xOi1kZaI0eWDREZv/ArcGIS/rest/services/"
        "NTAD_North_American_Rail_Network_Lines/FeatureServer/0")
PAGE_SIZE = 2000
FIELDS = "OBJECTID,FRAARCID,RROWNER1,DIVISION,SUBDIV,STATEAB,MILES"


def _length(coords) -> float:
    """Relative length of a part (flat-earth), used only to apportion the feature's mileage."""
    return sum(math.hypot((b[0] - a[0]) * math.cos(math.radians(a[1])), b[1] - a[1])
               for a, b in zip(coords, coords[1:]))


class NarnLinesLoader(Loader):
    name = "narn_lines"
    raw_table = "raw.narn_lines"
    clean_view = "clean.narn_lines"
    required_fields = {"id", "owner", "subdiv", "coords"}

    def upstream_version(self, client) -> str | None:
        r = client.get(BASE, params={"f": "json"})
        r.raise_for_status()
        edited = r.json().get("editingInfo", {}).get("dataLastEditDate")
        return str(edited) if edited else None

    def fetch(self, client) -> Iterator[dict]:
        last = 0
        while True:
            # Page by OBJECTID rather than offset, which stays correct and fast on large layers.
            r = client.get(f"{BASE}/query", params={
                "where": f"COUNTRY='US' AND OBJECTID>{last}", "outFields": FIELDS,
                "orderByFields": "OBJECTID", "resultRecordCount": PAGE_SIZE,
                "outSR": 4326, "geometryPrecision": 5, "f": "geojson"})
            r.raise_for_status()
            body = r.json()
            if "features" not in body:        # ArcGIS reports errors with HTTP 200
                raise SchemaDrift(f"narn_lines: query failed: {str(body)[:200]}")
            features = body["features"]
            if not features:
                return
            for f in features:
                p, g = f["properties"], f.get("geometry") or {}
                last = p["OBJECTID"]
                parts = {"LineString": [g.get("coordinates")], "MultiLineString": g.get("coordinates")}
                coords_list = parts.get(g.get("type"), [])
                sizes = [_length(c) for c in coords_list]
                for coords, size in zip(coords_list, sizes):
                    yield {"id": p["FRAARCID"], "owner": p["RROWNER1"], "division": p["DIVISION"],
                           "subdiv": p["SUBDIV"], "state": p["STATEAB"],
                           "miles": None if p["MILES"] is None else p["MILES"] * size / (sum(sizes) or 1),
                           "coords": coords}
