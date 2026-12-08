"""STB EP 724 weekly rail service metrics via the STB Open Data portal (Opendatasoft).

The legacy consolidated xlsx is discontinued after 2026-12-31; the portal is the long-term source.
The portal is labelled beta, so schema checks are strict (see Loader.required_fields).
"""
from __future__ import annotations

import json
from typing import Iterator

from railmetry.sources.base import Loader, log

BASE = "https://opendata.stb.gov/api/explore/v2.1/catalog/datasets/ep724-public-data"


STB_SELECT = (
    "railroad_mark,railroad_name,measure_name_analytics,measure_name_full,"
    "sub_measure_analytics,report_period_start_date_analytics,"
    "report_period_end_date_analytics,fact_value_analytics,measure_units,data_element_num"
)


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
        with client.stream("GET", f"{BASE}/exports/jsonl", params={"select": STB_SELECT}) as r:
            r.raise_for_status()
            for line in r.iter_lines():
                if line.strip():
                    yield json.loads(line)

    def fetch_raw_json_lines(self, client) -> Iterator[str] | None:
        # Respect test stubs that override instance.fetch directly.
        if "fetch" in self.__dict__:
            return None

        def _gen() -> Iterator[str]:
            with client.stream("GET", f"{BASE}/exports/jsonl", params={"select": STB_SELECT}) as r:
                r.raise_for_status()
                for line in r.iter_lines():
                    s = line.strip()
                    if s:
                        yield s

        return _gen()

    def post_check(self, conn) -> str | None:
        # clean.stb_ep724 is DISTINCT ON (railroad_mark, measure, sub_measure, period_start)
        # WHERE period_start IS NOT NULL, so dups == (raw_total - undated) - clean_total
        # without needing a second 1.5M-row GROUP BY over raw.stb_ep724.
        raw_total, undated = conn.execute(
            """SELECT count(*)::bigint,
                      count(*) FILTER (
                          WHERE public.try_date(payload->>'report_period_start_date_analytics') IS NULL
                      )::bigint
               FROM raw.stb_ep724"""
        ).fetchone()
        (clean_total,) = conn.execute("SELECT count(*)::bigint FROM clean.stb_ep724").fetchone()
        dups = max((raw_total - undated) - clean_total, 0)
        warnings = []
        if dups:
            warnings.append(f"{dups} rows share a (railroad, measure, sub-measure, week) key; the portal has "
                            "no amendment flag, so which value is newer is unknown")
        if undated:
            warnings.append(f"{undated} rows have an unparseable week start and are excluded from clean.stb_ep724")
        if not warnings:
            return None
        msg = "WARNING: " + "; ".join(warnings)
        log.warning("stb_ep724: %s", msg)
        return msg
