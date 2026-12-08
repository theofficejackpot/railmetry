"""National Weather Service 7-day forecast (api.weather.gov, no key) for the 1-degree cells that
named rail subdivisions pass through."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Iterator

import httpx

from railmetry.sources.base import Loader, LoadResult, NotReady, SchemaDrift, http_client, log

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

    def _get(
        self,
        client,
        url,
        *,
        stop: threading.Event | None = None,
        rate_limit=None,
    ) -> dict | None:
        for attempt in (1, 2, 3):
            if stop is not None and stop.is_set():
                return None
            if rate_limit is not None and not rate_limit():
                return None
            try:
                r = client.get(url, headers={"Accept": "application/geo+json"})
                if r.status_code == 200:
                    return r.json()["properties"]
                if r.status_code == 404:
                    return None
            except (httpx.HTTPError, ValueError, KeyError) as e:     # includes a 200 that is not the JSON expected
                log.warning("nws_forecast: %s for %s", type(e).__name__, url)
            if attempt < 3:
                wait = self.delay * 10 * attempt
                if wait > 0:
                    if stop is not None:
                        if stop.wait(wait):
                            return None
                    else:
                        time.sleep(wait)
        return None

    def _fetch_one(
        self,
        client,
        cell: tuple[int, int, float, float],
        *,
        stop: threading.Event | None = None,
        rate_limit=None,
    ) -> dict | None:
        cell_lat, cell_lon, lat, lon = cell
        url = self._urls.get((cell_lat, cell_lon))
        data = self._get(client, url, stop=stop, rate_limit=rate_limit) if url else None
        if data is None:
            if stop is not None and stop.is_set():
                return None
            point = self._get(client, POINTS.format(lat=lat, lon=lon), stop=stop, rate_limit=rate_limit)
            url = point and point.get("forecast")
            data = self._get(client, url, stop=stop, rate_limit=rate_limit) if url else None
        if not data or not data.get("periods"):
            return None
        return {
            "cell_lat": cell_lat, "cell_lon": cell_lon, "url": url,
            "generated": data.get("generatedAt"),
            "periods": [
                {"start": p["startTime"][:10], "day": p["isDaytime"], "temp_f": p["temperature"]}
                for p in data["periods"] if p.get("temperatureUnit") == "F"
            ],
        }

    def fetch(self, client) -> Iterator[dict]:
        ok = failed = in_a_row = 0
        allowed = (1 - MIN_SUCCESS) * len(self._cells)
        is_mock = isinstance(getattr(client, "_transport", None), httpx.MockTransport)

        # Probe sequentially until the first cell succeeds so an NWS outage trips MAX_CONSECUTIVE
        # in <= 30 requests without fanning out hundreds of failing requests.
        idx = 0
        n_cells = len(self._cells)
        while idx < n_cells and ok == 0:
            rec = self._fetch_one(client, self._cells[idx])
            idx += 1
            if self.delay:
                time.sleep(self.delay)
            if rec is None:
                failed += 1
                in_a_row += 1
                if failed > allowed or in_a_row >= MAX_CONSECUTIVE:
                    raise SchemaDrift(f"nws_forecast: giving up after {failed} failed cells ({ok} succeeded)")
                continue
            ok += 1
            in_a_row = 0
            yield rec

        rest = self._cells[idx:]
        if not rest:
            return

        if len(rest) > 2 and not is_mock:
            # Polite token-bucket rate limiter (~10 req/s max) across up to 8 concurrent workers,
            # applied to every HTTP request, with one pooled httpx.Client per worker thread.
            stop = threading.Event()
            gate_lock = threading.Lock()
            next_slot = [time.monotonic()]
            step = self.delay if self.delay > 0 else 0.0

            def _acquire_slot() -> bool:
                if stop.is_set():
                    return False
                if step <= 0:
                    return True
                with gate_lock:
                    now = time.monotonic()
                    wait = max(0.0, next_slot[0] - now)
                    next_slot[0] = max(now, next_slot[0]) + step
                if wait > 0 and stop.wait(wait):
                    return False
                return not stop.is_set()

            tls = threading.local()
            clients_lock = threading.Lock()
            clients: list[httpx.Client] = []

            def _thread_client() -> httpx.Client:
                c = getattr(tls, "client", None)
                if c is None:
                    c = http_client()
                    tls.client = c
                    with clients_lock:
                        clients.append(c)
                return c

            def _worker(cell):
                if stop.is_set():
                    return None
                return self._fetch_one(_thread_client(), cell, stop=stop, rate_limit=_acquire_slot)

            pool = ThreadPoolExecutor(max_workers=8)
            try:
                futures = [pool.submit(_worker, cell) for cell in rest]
                for fut in futures:
                    rec = fut.result()
                    if rec is None:
                        failed += 1
                        in_a_row += 1
                        if failed > allowed or in_a_row >= MAX_CONSECUTIVE:
                            raise SchemaDrift(
                                f"nws_forecast: giving up after {failed} failed cells ({ok} succeeded)"
                            )
                        continue
                    ok += 1
                    in_a_row = 0
                    yield rec
            finally:
                stop.set()
                pool.shutdown(wait=True, cancel_futures=True)
                with clients_lock:
                    for c in clients:
                        c.close()
            return

        for cell in rest:
            rec = self._fetch_one(client, cell)
            if self.delay:
                time.sleep(self.delay)
            if rec is None:
                failed += 1
                in_a_row += 1
                if failed > allowed or in_a_row >= MAX_CONSECUTIVE:
                    raise SchemaDrift(f"nws_forecast: giving up after {failed} failed cells ({ok} succeeded)")
                continue
            ok += 1
            in_a_row = 0
            yield rec
