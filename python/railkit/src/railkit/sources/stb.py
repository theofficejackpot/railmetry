"""STB EP 724 weekly rail service metrics via the STB Open Data portal (Opendatasoft).

The legacy consolidated xlsx is discontinued after 2026-12-31; the portal is the long-term source.
The portal is labelled beta, so schema checks are strict (see Loader.required_fields).
"""
from __future__ import annotations

import json
from typing import Iterator

from railkit.sources.base import Loader

BASE = "https://opendata.stb.gov/api/explore/v2.1/catalog/datasets/ep724-public-data"


class StbEp724Loader(Loader):
    name = "stb_ep724"
    raw_table = "raw.stb_ep724"
    clean_view = "clean.stb_ep724"
    required_fields = {"railroad_mark", "measure_name_analytics", "fact_value_analytics",
                       "report_period_start_date_analytics"}

    def upstream_version(self, client) -> str | None:
        r = client.get(BASE)
        r.raise_for_status()
        metas = r.json().get("metas", {}).get("default", {})
        return metas.get("data_processed") or metas.get("modified")

    def fetch(self, client) -> Iterator[dict]:
        with client.stream("GET", f"{BASE}/exports/jsonl") as r:
            r.raise_for_status()
            for line in r.iter_lines():
                if line.strip():
                    yield json.loads(line)

    def post_check(self, conn) -> str | None:
        (raw,) = conn.execute("SELECT count(*) FROM raw.stb_ep724").fetchone()
        (clean,) = conn.execute("SELECT count(*) FROM clean.stb_ep724").fetchone()
        if raw != clean:
            return (f"WARNING: {raw - clean} rows collapsed by duplicate (railroad, measure, "
                    "sub-measure, week) keys; the portal has no amendment flag, so which value "
                    "is newer is unknown")
        return None
