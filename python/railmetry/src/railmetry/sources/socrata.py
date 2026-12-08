"""Generic loader for data.transportation.gov (Socrata SODA2) datasets."""
from __future__ import annotations

import os
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Iterator

import httpx

from railmetry.sources.base import Loader, http_client

HOST = "https://data.transportation.gov"
RETRYABLE = {429, 500, 502, 503, 504}


class _Transient(Exception):
    """Retryable HTTP status (rate limit or server error)."""


class _Cancelled(Exception):
    """Internal signal that parallel shard fetching was aborted."""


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

    def _get(self, client, url, *, _stop: threading.Event | None = None, **params) -> httpx.Response:
        auth = self._auth()
        for attempt in range(5):
            if _stop is not None and _stop.is_set():
                raise _Cancelled()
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
                if _stop is not None:
                    if _stop.wait(wait):
                        raise _Cancelled()
                else:
                    time.sleep(wait)
        raise AssertionError("unreachable")

    def upstream_version(self, client) -> str | None:
        # Use the /api/views *metadata* endpoint (not the deprecated rows.csv download).
        meta = self._get(client, f"{HOST}/api/views/{self.dataset_id}.json").json()
        v = meta.get("rowsUpdatedAt")
        return str(v) if v else None

    def _fetch_clause_pages(
        self, client, url: str, clause: str | None, stop: threading.Event | None = None
    ) -> Iterator[list[dict]]:
        where = f"({self.where}) AND ({clause})" if (self.where and self.shards) else clause
        offset = 0
        while True:
            if stop is not None and stop.is_set():
                return
            params: dict[str, object] = {"$limit": self.page_size, "$offset": offset, "$order": ":id"}
            if self.select:
                params["$select"] = ",".join(self.select)
            if where:
                params["$where"] = where
            page = self._get(client, url, _stop=stop, **params).json()
            if page:
                yield page
            if len(page) < self.page_size:
                break
            offset += self.page_size

    def _fetch_clause(self, client, url: str, clause: str | None) -> Iterator[dict]:
        for page in self._fetch_clause_pages(client, url, clause):
            yield from page

    def fetch(self, client) -> Iterator[dict]:
        url = f"{HOST}/resource/{self.dataset_id}.json"
        clauses = list(self.shards) if self.shards else [self.where]
        # Parallelize multi-shard pulls over real HTTP with bounded-memory page streaming,
        # while keeping single-shard or mocked fetches strictly sequential.
        is_mock = isinstance(getattr(client, "_transport", None), httpx.MockTransport)
        if len(clauses) > 1 and not is_mock:
            workers = min(len(clauses), 4 if os.environ.get("SOCRATA_APP_TOKEN") else 2)
            q: queue.Queue[tuple[str, object]] = queue.Queue(maxsize=workers * 2)
            stop = threading.Event()

            def _put(item: tuple[str, object]) -> bool:
                while not stop.is_set():
                    try:
                        q.put(item, timeout=0.1)
                        return True
                    except queue.Full:
                        continue
                return False

            def _pull(cl: str | None) -> None:
                if stop.is_set():
                    return
                try:
                    with http_client() as wclient:
                        for page in self._fetch_clause_pages(wclient, url, cl, stop=stop):
                            if not _put(("page", page)):
                                return
                except _Cancelled:
                    return
                except Exception as exc:
                    stop.set()
                    while True:
                        try:
                            q.put_nowait(("err", exc))
                            break
                        except queue.Full:
                            try:
                                q.get_nowait()
                            except queue.Empty:
                                pass
                    return
                _put(("done", None))

            pool = ThreadPoolExecutor(max_workers=workers)
            try:
                for cl in clauses:
                    pool.submit(_pull, cl)
                remaining = len(clauses)
                while remaining > 0:
                    kind, payload = q.get()
                    if kind == "page":
                        yield from payload  # type: ignore[misc]
                    elif kind == "done":
                        remaining -= 1
                    elif kind == "err":
                        raise payload  # type: ignore[misc]
            finally:
                stop.set()
                while True:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        break
                pool.shutdown(wait=True, cancel_futures=True)
            return

        for clause in clauses:
            yield from self._fetch_clause(client, url, clause)

    def post_check(self, conn) -> str | None:
        parts = []
        if self.select:
            parts.append(f"select({len(self.select)}): " + ",".join(self.select))
        if self.where:
            parts.append(f"where: {self.where}")
        if self.shards:
            parts.append(f"shards({len(self.shards)})")
        return "; ".join(parts) if parts else None
