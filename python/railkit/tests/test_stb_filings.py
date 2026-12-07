import datetime as dt
import io

import httpx
import openpyxl
import pytest

from railkit.sources import stb_filings as f
from railkit.sources.base import SchemaDrift


def sheet(began, ended, speed=24.5, dwell=26.2, label="System"):
    wb = openpyxl.Workbook()
    for row in (["EP 724"], ["Railroad:", "X", "Date Week Began:", began], ["Date Week Ended: ", ended],
                ["1. Average Train Speed"], ["Intermodal", 32], [label, speed],
                ["2. Weekly Average Terminal Dwell"], ["Barstow", 31], [label, dwell],
                ["3. Weekly Average Cars On Line"], ["System", 999999]):
        wb.active.append(row)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


@pytest.mark.parametrize("began,ended,label", [
    (dt.datetime(2017, 5, 13), dt.datetime(2017, 5, 19), "System"),
    ("2017/05/13", "2017/05/19", "System (U.S. Average)"),
    ("05/13/2017", "05/19/2017", "System Average"),
    (42868, 42874, "System"),
])
def test_parses_each_railroad_layout(began, ended, label):
    p = f.build_payload(sheet(began, ended, label=label), dt.date(2017, 5, 24))["parsed"]
    assert p == {"week_began": "2017-05-13", "week_ended": "2017-05-19", "speed": 24.5, "dwell": 26.2}


def test_year_typo_is_repaired_and_nonsense_rejected():
    p = f.build_payload(sheet("2016-05-13", "2017-05-19"), dt.date(2017, 5, 24))["parsed"]
    assert p["week_began"] == "2017-05-13"
    stale = f.build_payload(sheet("2015-01-03", "2015-01-09"), dt.date(2017, 5, 24))
    assert stale["parsed"] is None and "does not fit" in stale["error"]
    bad = f.build_payload(sheet("2017-05-13", "2017-05-19", speed=None), dt.date(2017, 5, 24))
    assert bad["parsed"] is None and "speed" in bad["error"]


def page(names):
    return "".join(f'<a href="https://www.stb.gov/wp-content/uploads/files/rsir/{n}">x</a>' for n in names)


def test_list_filings_filters_railroads_dates_and_formats():
    got = f.list_filings(page(["BNSF/BNSF%20Data%202017-05-24.xlsx", "CN/cn_data_2017-05-24.xls",
                               "BNSF/bnsf_data_2016-05-25.xlsx", "UP/up_data_2017-05-24.pdf",
                               "KCS/kcs_data_2017-05-24.xlsx"]))
    assert [(rr, d.isoformat()) for _, rr, d in got] == [("BNSF", "2017-05-24"), ("CN", "2017-05-24")]


def test_loader_is_incremental_and_marks_csx_as_csxt(conn):
    names = ["CSX/csx_data_2017-05-24.xlsx"]
    downloads = []

    def handler(request):
        if request.url.path.endswith("/rail-service-data/"):
            return httpx.Response(200, text=page(names))
        downloads.append(str(request.url))
        return httpx.Response(200, content=sheet("2017-05-13", "2017-05-19"))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    loader = f.StbFilingsLoader(delay=0)
    assert loader.refresh(conn, client=client).status == "loaded"
    assert loader.refresh(conn, client=client).status == "skipped"
    assert len(downloads) == 1
    assert loader.refresh(conn, force=True, client=client).status == "loaded" and len(downloads) == 1
    row = conn.execute("SELECT railroad_mark, system_speed_mph, system_dwell_hours FROM clean.stb_filings").fetchone()
    assert (row[0], float(row[1]), float(row[2])) == ("CSXT", 24.5, 26.2)


def test_page_without_links_fails_loudly(conn):
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html></html>")))
    with pytest.raises(SchemaDrift):
        f.StbFilingsLoader(delay=0).refresh(conn, client=client)
