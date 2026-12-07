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
from typing import Iterator

import httpx

from railmetry.sources.base import Loader, SchemaDrift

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

    def upstream_version(self, client: httpx.Client) -> str | None:
        parts = []
        for y in self._years():
            r = client.head(URL.format(y=y))
            if r.status_code == 404:        # final file not published yet
                continue
            r.raise_for_status()
            parts.append(f"{y}:{r.headers.get('last-modified', r.headers.get('content-length'))}")
        return ";".join(parts) or None

    def fetch(self, client: httpx.Client) -> Iterator[dict]:
        for y in self._years():
            with tempfile.TemporaryFile() as tmp:
                with client.stream("GET", URL.format(y=y)) as r:
                    if r.status_code == 404:
                        continue
                    r.raise_for_status()
                    for chunk in r.iter_bytes():
                        tmp.write(chunk)
                tmp.seek(0)
                with zipfile.ZipFile(tmp) as z:
                    member = next(n for n in z.namelist() if n.lower().endswith("accident.csv"))
                    with z.open(member) as f:
                        reader = csv.DictReader(io.TextIOWrapper(f, encoding="latin-1"))
                        # latin-1 decoding turns a UTF-8 BOM into 'ï»¿'; strip it from the first header.
                        reader.fieldnames = [h.lstrip("\ufeff").removeprefix("ï»¿").strip()
                                             for h in (reader.fieldnames or [])]
                        missing = self.required_fields - set(reader.fieldnames)
                        if missing:
                            raise SchemaDrift(f"fars_crashes {y}: columns missing from CSV: {sorted(missing)}")
                        for row in reader:
                            yield {k: row.get(k) for k in KEEP}
