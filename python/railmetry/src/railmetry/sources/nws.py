"""National Weather Service 7-day forecast (api.weather.gov, no key) for the 1-degree cells that
named rail subdivisions pass through."""
from __future__ import annotations

import time
from typing import Iterator

import httpx

from railmetry.sources.base import Loader, LoadResult, NotReady, SchemaDrift, log

POINTS = "https://api.weather.gov/points/{lat},{lon}"
MIN_SUCCESS = 0.8
MAX_CONSECUTIVE = 10          # this many cells failing in a row means the service is down


class NwsForecastLoader(Loader):
    name = "nws_forecast"
    raw_table = "raw.nws_forecast"
    clean_view = "clean.nws_forecast"
    required_fields = {"cell_lat", "cell_lon", "periods"}

    def __init__(self, delay: float = 0.1):
        self.delay = delay
        self._cells: list = []
        self._urls: dict = {}

    def refresh(self, conn, force: bool = False, client=None) -> LoadResult:
        # Which cells to ask for, and forecast URLs already looked up, come from the database.
        self._cells = conn.execute(
            """SELECT DISTINCT ON (c->>0, c->>1) (c->>0)::int, (c->>1)::int, (c->>2)::float8, (c->>3)::float8
               FROM mart.subdivision, jsonb_array_elements(cells) c
               ORDER BY c->>0, c->>1, owner, subdivision""").fetchall()
        self._urls = {(a, b): u for a, b, u in conn.execute(
            "SELECT (payload->>'cell_lat')::int, (payload->>'cell_lon')::int, payload->>'url' FROM raw.nws_forecast")}
        if not self._cells:
            raise NotReady("no subdivisions built yet; run `railmetry build-sections`")
        return super().refresh(conn, force, client)

    def upstream_version(self, client) -> str | None:
        return None          # forecasts change continuously

    def _get(self, client, url) -> dict | None:
        for attempt in (1, 2, 3):
            try:
                r = client.get(url, headers={"Accept": "application/geo+json"})
                if r.status_code == 200:
                    return r.json()["properties"]
                if r.status_code == 404:
                    return None
            except (httpx.HTTPError, ValueError, KeyError) as e:     # includes a 200 that is not the JSON expected
                log.warning("nws_forecast: %s for %s", type(e).__name__, url)
            time.sleep(self.delay * 10 * attempt)
        return None

    def fetch(self, client) -> Iterator[dict]:
        ok = failed = in_a_row = 0
        allowed = (1 - MIN_SUCCESS) * len(self._cells)
        for cell_lat, cell_lon, lat, lon in self._cells:
            url = self._urls.get((cell_lat, cell_lon))
            data = self._get(client, url) if url else None
            if data is None:
                point = self._get(client, POINTS.format(lat=lat, lon=lon))
                url = point and point.get("forecast")
                data = self._get(client, url) if url else None
            time.sleep(self.delay)
            if not data or not data.get("periods"):
                failed += 1
                in_a_row += 1
                if failed > allowed or in_a_row >= MAX_CONSECUTIVE:
                    raise SchemaDrift(f"nws_forecast: giving up after {failed} failed cells ({ok} succeeded)")
                continue
            ok += 1
            in_a_row = 0
            yield {"cell_lat": cell_lat, "cell_lon": cell_lon, "url": url, "generated": data.get("generatedAt"),
                   "periods": [{"start": p["startTime"][:10], "day": p["isDaytime"], "temp_f": p["temperature"]}
                               for p in data["periods"] if p.get("temperatureUnit") == "F"]}
