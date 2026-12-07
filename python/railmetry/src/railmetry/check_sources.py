"""Smoke-test that every planned data source is reachable and shaped as expected.

Read-only: tiny queries only (counts, 1-row samples, HEAD requests).
"""
from __future__ import annotations

import httpx

UA = {"User-Agent": "railmetry-source-check/0.0.1"}
SOCRATA = "https://data.transportation.gov/resource"
NARN = ("https://services.arcgis.com/xOi1kZaI0eWDREZv/arcgis/rest/services/"
        "NTAD_North_American_Rail_Network_Lines/FeatureServer/0/query")


def _count(c: httpx.Client, url: str, params: dict | None = None) -> str:
    r = c.get(url, params=params)
    r.raise_for_status()
    return r.text


def checks(c: httpx.Client):
    def socrata(sid):
        j = c.get(f"{SOCRATA}/{sid}.json", params={"$select": "count(*)"})
        j.raise_for_status()
        return f"rows={list(j.json()[0].values())[0]}"

    yield "FRA Form 54 accidents (85tf-25kj)", lambda: socrata("85tf-25kj")
    yield "FRA Form 57 crossing incidents (7wn6-i5b9)", lambda: socrata("7wn6-i5b9")
    yield "FRA Form 55a casualties (rash-pd2d)", lambda: socrata("rash-pd2d")
    yield "FRA Form 71 crossing inventory (m2f8-22s6)", lambda: socrata("m2f8-22s6")

    def stb():
        r = c.get("https://opendata.stb.gov/api/explore/v2.1/catalog/datasets/"
                  "ep724-public-data/records", params={"limit": 1})
        r.raise_for_status()
        return f"rows={r.json()['total_count']}"
    yield "STB EP 724 (opendata.stb.gov)", stb

    def narn():
        r = c.get(NARN, params={"where": "1=1", "returnCountOnly": "true", "f": "json"})
        r.raise_for_status()
        return f"features={r.json()['count']}"
    yield "BTS NARN lines (ArcGIS)", narn

    yield "BTS freight indicators (y5ut-ibwt)", lambda: (
        "rows=" + str(c.get("https://data.bts.gov/resource/y5ut-ibwt.json",
                            params={"$select": "count(*)"}).json()[0]["count"]))

    def fema():
        r = c.get("https://www.fema.gov/api/open/v2/DisasterDeclarationsSummaries",
                  params={"$top": 1, "$count": "true"})
        r.raise_for_status()
        return f"rows={r.json()['metadata']['count']}"
    yield "FEMA disaster declarations", fema

    def storm():
        r = c.get("https://www.ncei.noaa.gov/pub/data/swdi/stormevents/csvfiles/")
        r.raise_for_status()
        n = r.text.count("StormEvents_details-ftp_v1.0_d")
        return f"details-file links={n}"
    yield "NOAA Storm Events listing", storm

    def fars():
        r = c.head("https://static.nhtsa.gov/nhtsa/downloads/FARS/2023/National/"
                   "FARS2023NationalCSV.zip")
        r.raise_for_status()
        return f"2023 zip bytes={r.headers.get('content-length')}"
    yield "NHTSA FARS 2023 bulk zip", fars

    def ecfr():
        r = c.get("https://www.ecfr.gov/api/versioner/v1/full/2026-12-01/title-49.xml",
                  params={"part": "213"}, headers={"Accept-Encoding": "gzip"})
        r.raise_for_status()
        return f"part 213 bytes={len(r.content)}"
    yield "eCFR 49 CFR Part 213", ecfr

    def aorc():
        r = c.get("https://noaa-nws-aorc-v1-1-1km.s3.amazonaws.com/",
                  params={"list-type": 2, "max-keys": 1, "delimiter": "/"})
        r.raise_for_status()
        return "S3 bucket listable"
    yield "NOAA AORC (AWS open data)", aorc

    def waybill():
        r = c.get("https://www.stb.gov/reports-data/waybill/")
        r.raise_for_status()
        return f"page ok, mentions 'Public Use'={'Public Use' in r.text}"
    yield "STB Public Use Waybill page", waybill


def run() -> int:
    failed = 0
    with httpx.Client(headers=UA, timeout=60, follow_redirects=True) as c:
        for name, fn in checks(c):
            try:
                print(f"OK    {name}: {fn()}")
            except Exception as e:  # report and continue
                failed += 1
                print(f"FAIL  {name}: {type(e).__name__}: {e}")
    return failed
