"""NHTSA FARS crash data (bulk annual zips from static.nhtsa.gov; no key).

The CrashAPI blocks automated clients, so bulk files are the supported route. Only the ACCIDENT
table is kept (one row per crash); fields are limited to what linkage and crash context need.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from typing import Iterator

import httpx

from railmetry.sources.base import Loader, SchemaDrift, http_client

URL = "https://static.nhtsa.gov/nhtsa/downloads/FARS/{y}/National/FARS{y}NationalCSV.zip"
FIRST_YEAR = 2015
KEEP = ["ST_CASE", "YEAR", "MONTH", "DAY", "HOUR", "MINUTE", "STATE", "STATENAME", "COUNTY",
        "CITYNAME", "LATITUDE", "LONGITUD", "FATALS", "RAIL", "RELJCT2NAME", "ROUTENAME", "TWAY_ID"]


class FarsLoader(Loader):
    name = "fars_crashes"
    raw_table = "raw.fars_crashes"
    clean_view = "clean.fars_crashes"
    required_fields = {"ST_CASE", "YEAR", "MONTH", "DAY", "HOUR", "MINUTE", "STATE", "LATITUDE",
                       "LONGITUD", "FATALS", "RAIL"}

    def __init__(self, first_year: int = FIRST_YEAR, last_year: int | None = None):
        self.first_year = first_year
        self.last_year = last_year or dt.date.today().year - 1

    def _years(self):
        return range(self.first_year, self.last_year + 1)

    def _fetch_year_rows(self, client: httpx.Client, y: int) -> list[dict]:
        out: list[dict] = []
        with tempfile.TemporaryFile() as tmp:
            with client.stream("GET", URL.format(y=y)) as r:
                if r.status_code == 404:
                    return out
                r.raise_for_status()
                for chunk in r.iter_bytes():
                    tmp.write(chunk)
            tmp.seek(0)
            with zipfile.ZipFile(tmp) as z:
                member = next(n for n in z.namelist() if n.lower().endswith("accident.csv"))
                with z.open(member) as f:
                    reader = csv.reader(io.TextIOWrapper(f, encoding="latin-1", newline=""))
                    raw_header = next(reader, None) or []
                    # latin-1 decoding turns a UTF-8 BOM into 'ï»¿'; strip it from the first header.
                    header = [h.lstrip("\ufeff").removeprefix("ï»¿").strip() for h in raw_header]
                    col_idx = {h: i for i, h in enumerate(header)}
                    missing = self.required_fields - set(col_idx)
                    if missing:
                        raise SchemaDrift(f"fars_crashes {y}: columns missing from CSV: {sorted(missing)}")
                    keep_pairs = [(k, col_idx.get(k)) for k in KEEP]
                    for row in reader:
                        if not row:
                            continue
                        rlen = len(row)
                        out.append({k: (row[idx] if idx is not None and idx < rlen else None) for k, idx in keep_pairs})
        return out

    def upstream_version(self, client: httpx.Client) -> str | None:
        years = list(self._years())
        is_mock = isinstance(getattr(client, "_transport", None), httpx.MockTransport)

        def _head(y: int, c: httpx.Client) -> str | None:
            r = c.head(URL.format(y=y))
            if r.status_code == 404:        # final file not published yet
                return None
            r.raise_for_status()
            return f"{y}:{r.headers.get('last-modified', r.headers.get('content-length'))}"

        if len(years) > 1 and not is_mock:
            def _worker(y: int) -> str | None:
                with http_client() as c:
                    return _head(y, c)
            pool = ThreadPoolExecutor(max_workers=min(6, len(years)))
            try:
                futures = [pool.submit(_worker, y) for y in years]
                parts = [p for f in futures if (p := f.result())]
            finally:
                pool.shutdown(wait=True, cancel_futures=True)
        else:
            parts = [p for y in years if (p := _head(y, client))]
        return ";".join(parts) or None

    def fetch(self, client: httpx.Client) -> Iterator[dict]:
        years = list(self._years())
        is_mock = isinstance(getattr(client, "_transport", None), httpx.MockTransport)
        if len(years) > 1 and not is_mock:
            def _worker(y: int) -> list[dict]:
                with http_client() as c:
                    return self._fetch_year_rows(c, y)
            pool = ThreadPoolExecutor(max_workers=min(6, len(years)))
            try:
                futures = [pool.submit(_worker, y) for y in years]
                for f in futures:
                    yield from f.result()
            finally:
                pool.shutdown(wait=True, cancel_futures=True)
            return
        for y in years:
            yield from self._fetch_year_rows(client, y)
