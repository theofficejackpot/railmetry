"""Generic loader for data.transportation.gov (Socrata SODA2) datasets."""
from __future__ import annotations

import os
import time
from typing import Iterator

import httpx

from railkit.sources.base import Loader

HOST = "https://data.transportation.gov"
RETRYABLE = {429, 500, 502, 503, 504}


class _Transient(Exception):
    """Retryable HTTP status (rate limit or server error)."""


class SocrataLoader(Loader):
    def __init__(self, name, dataset_id, raw_table, clean_view, required_fields, page_size=50_000,
                 select=None):
        self.name, self.dataset_id = name, dataset_id
        self.raw_table, self.clean_view = raw_table, clean_view
        self.required_fields, self.page_size = set(required_fields), page_size
        self.select = select  # optional $select list: fetch only the columns the clean view uses

    def _headers(self) -> dict:
        tok = os.environ.get("SOCRATA_APP_TOKEN")
        return {"X-App-Token": tok} if tok else {}

    def _get(self, client, url, **params) -> httpx.Response:
        for attempt in range(5):
            wait = 2 ** attempt
            try:
                r = client.get(url, params=params, headers=self._headers())
                if r.status_code in RETRYABLE and attempt < 4:
                    ra = r.headers.get("Retry-After", "")
                    wait = min(int(ra), 60) if ra.isdigit() else wait
                    raise _Transient(r.status_code)
                r.raise_for_status()           # permanent 4xx, or the final retryable failure
                return r
            except (httpx.TransportError, _Transient):
                if attempt == 4:
                    raise
                time.sleep(wait)
        raise AssertionError("unreachable")

    def upstream_version(self, client) -> str | None:
        # Use the /api/views *metadata* endpoint (not the deprecated rows.csv download).
        meta = self._get(client, f"{HOST}/api/views/{self.dataset_id}.json").json()
        v = meta.get("rowsUpdatedAt")
        return str(v) if v else None

    def fetch(self, client) -> Iterator[dict]:
        url = f"{HOST}/resource/{self.dataset_id}.json"
        offset = 0
        while True:
            params = {"$limit": self.page_size, "$offset": offset, "$order": ":id"}
            if self.select:
                params["$select"] = ",".join(self.select)
            page = self._get(client, url, **params).json()
            yield from page
            if len(page) < self.page_size:
                return
            offset += self.page_size
