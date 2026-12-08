"""OpenFEMA DisasterDeclarationsSummaries v2 (OData paging, no key)."""
from __future__ import annotations

from typing import Iterator

from railmetry.sources.base import Loader

URL = "https://www.fema.gov/api/open/v2/DisasterDeclarationsSummaries"
PAGE = 10_000  # documented per-call cap
FEMA_SELECT = (
    "id,disasterNumber,declarationType,incidentType,declarationTitle,"
    "state,fipsStateCode,fipsCountyCode,declarationDate,incidentBeginDate,incidentEndDate"
)


class FemaLoader(Loader):
    name = "fema_declarations"
    raw_table = "raw.fema_declarations"
    clean_view = "clean.fema_declarations"
    required_fields = {"disasterNumber", "state", "fipsStateCode", "fipsCountyCode", "incidentBeginDate"}

    def upstream_version(self, client) -> str | None:
        r = client.get(URL, params={"$top": 1, "$orderby": "lastRefresh desc", "$select": "lastRefresh"})
        r.raise_for_status()
        rows = r.json().get("DisasterDeclarationsSummaries", [])
        return rows[0]["lastRefresh"] if rows else None

    def fetch(self, client) -> Iterator[dict]:
        skip = 0
        while True:
            r = client.get(URL, params={
                "$top": PAGE, "$skip": skip, "$orderby": "id", "$select": FEMA_SELECT,
            })
            r.raise_for_status()
            page = r.json()["DisasterDeclarationsSummaries"]
            yield from page
            if len(page) < PAGE:
                return
            skip += PAGE
