"""National Weather Service 7-day forecast (api.weather.gov, no key) for the 1-degree cells that
named rail subdivisions pass through."""
from __future__ import annotations

import time
from typing import Iterator

import httpx

from railkit.sources.base import Loader, LoadResult, SchemaDrift, log

POINTS = "https://api.weather.gov/points/{lat},{lon}"
MIN_SUCCESS = 0.8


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
            raise ValueError("no subdivisions built yet; run `railkit build-sections`")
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
            except httpx.HTTPError as e:
                log.warning("nws_forecast: %s for %s", type(e).__name__, url)
            time.sleep(self.delay * 10 * attempt)
        return None

    def fetch(self, client) -> Iterator[dict]:
        ok = 0
        for cell_lat, cell_lon, lat, lon in self._cells:
            url = self._urls.get((cell_lat, cell_lon))
            data = self._get(client, url) if url else None
            if data is None:
                point = self._get(client, POINTS.format(lat=lat, lon=lon))
                url = point and point.get("forecast")
                data = self._get(client, url) if url else None
            time.sleep(self.delay)
            if not data or not data.get("periods"):
                continue
            ok += 1
            yield {"cell_lat": cell_lat, "cell_lon": cell_lon, "url": url, "generated": data.get("generatedAt"),
                   "periods": [{"start": p["startTime"][:10], "day": p["isDaytime"], "temp_f": p["temperature"]}
                               for p in data["periods"] if p.get("temperatureUnit") == "F"]}
        if ok < MIN_SUCCESS * len(self._cells):
            raise SchemaDrift(f"nws_forecast: only {ok} of {len(self._cells)} cells returned a forecast")
