"""Generic loader for data.transportation.gov (Socrata SODA2) datasets."""
from __future__ import annotations

import os
import time
from typing import Iterator

import httpx

from railmetry.sources.base import Loader

HOST = "https://data.transportation.gov"
RETRYABLE = {429, 500, 502, 503, 504}


class _Transient(Exception):
    """Retryable HTTP status (rate limit or server error)."""


class SocrataLoader(Loader):
    def __init__(self, name, dataset_id, raw_table, clean_view, required_fields, page_size=50_000,
                 select=None, where=None, shards=None):
        self.name, self.dataset_id = name, dataset_id
        self.raw_table, self.clean_view = raw_table, clean_view
        self.required_fields, self.page_size = set(required_fields), page_size
        self.select = select  # optional $select list: fetch only the columns the clean view uses
        self.where = where    # optional $where filter
        self.shards = shards  # optional list of mutually exclusive $where clauses to avoid deep $offset scans

    def _headers(self) -> dict:
        tok = os.environ.get("SOCRATA_APP_TOKEN")
        return {"X-App-Token": tok} if tok else {}

    def _auth(self) -> tuple[str, str] | None:
        key, secret = os.environ.get("SOCRATA_API_KEY"), os.environ.get("SOCRATA_API_SECRET")
        return (key, secret) if key and secret else None

    def _get(self, client, url, **params) -> httpx.Response:
        auth = self._auth()
        for attempt in range(5):
            wait = 2 ** attempt
            try:
                kw = {"params": params, "headers": self._headers()}
                if auth is not None:
                    kw["auth"] = auth
                r = client.get(url, **kw)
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
        clauses = list(self.shards) if self.shards else [self.where]
        for clause in clauses:
            where = f"({self.where}) AND ({clause})" if (self.where and self.shards) else clause
            offset = 0
            while True:
                params = {"$limit": self.page_size, "$offset": offset, "$order": ":id"}
                if self.select:
                    params["$select"] = ",".join(self.select)
                if where:
                    params["$where"] = where
                page = self._get(client, url, **params).json()
                yield from page
                if len(page) < self.page_size:
                    break
                offset += self.page_size

    def post_check(self, conn) -> str | None:
        parts = []
        if self.select:
            parts.append(f"select({len(self.select)}): " + ",".join(self.select))
        if self.where:
            parts.append(f"where: {self.where}")
        if self.shards:
            parts.append(f"shards({len(self.shards)})")
        return "; ".join(parts) if parts else None
