import io
import zipfile

import httpx
import pytest

from railmetry.sources.base import SchemaDrift
from railmetry.sources.fars import FarsLoader


def zip_with(header, rows):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("FARS2023NationalCSV/accident.csv", ",".join(header) + "\n" + "\n".join(rows) + "\n")
    return buf.getvalue()


def loader_for(payload):
    ld = FarsLoader(first_year=2023, last_year=2023)
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=payload)))
    return ld, client


FULL = ["ST_CASE", "YEAR", "MONTH", "DAY", "HOUR", "MINUTE", "STATE", "STATENAME", "COUNTY", "CITYNAME",
        "LATITUDE", "LONGITUD", "FATALS", "RAIL", "RELJCT2NAME", "ROUTENAME", "TWAY_ID"]


def test_fars_parses_rows_and_strips_bom():
    header = list(FULL); header[0] = "\ufeffST_CASE"
    ld, client = loader_for(zip_with(header, ["10058,2023,1,23,6,38,1,Alabama,113,X,32.4,-84.9,1,719020C,Y,R,T"]))
    rows = list(ld.fetch(client))
    assert rows[0]["ST_CASE"] == "10058" and rows[0]["RAIL"] == "719020C"


def test_fars_renamed_column_raises_schema_drift():
    header = [h if h != "LONGITUD" else "LONGITUDE" for h in FULL]
    ld, client = loader_for(zip_with(header, ["1,2023,1,1,1,1,1,A,1,C,1,1,1,0000000,x,r,t"]))
    with pytest.raises(SchemaDrift):
        list(ld.fetch(client))


def test_fars_missing_month_column_raises_schema_drift():
    header = [h for h in FULL if h != "MONTH"]
    ld, client = loader_for(zip_with(header, ["1,2023,1,1,1,1,A,1,C,1,1,1,0000000,x,r,t"]))
    with pytest.raises(SchemaDrift):
        list(ld.fetch(client))
