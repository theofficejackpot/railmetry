"""BTS NTAD North American Rail Network lines (US only) from the public ArcGIS feature service."""
from __future__ import annotations

from typing import Iterator

from railkit.sources.base import Loader, SchemaDrift

BASE = ("https://services.arcgis.com/xOi1kZaI0eWDREZv/ArcGIS/rest/services/"
        "NTAD_North_American_Rail_Network_Lines/FeatureServer/0")
PAGE_SIZE = 2000
FIELDS = "OBJECTID,FRAARCID,RROWNER1,DIVISION,SUBDIV,STATEAB,MILES"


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
                for coords in parts.get(g.get("type"), []):
                    yield {"id": p["FRAARCID"], "owner": p["RROWNER1"], "division": p["DIVISION"],
                           "subdiv": p["SUBDIV"], "state": p["STATEAB"], "miles": p["MILES"],
                           "coords": coords}
