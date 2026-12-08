import datetime as dt
import io

import httpx
import openpyxl
import pytest

from railmetry.sources import stb_filings as f
from railmetry.sources.base import SchemaDrift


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
    loader = f.StbFilingsLoader(delay=0, today=dt.date(2017, 5, 30))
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


def client_for(names, respond):
    def handler(request):
        if request.url.path.endswith("/rail-service-data/"):
            return httpx.Response(200, text=page(names))
        return respond(request)
    return httpx.Client(transport=httpx.MockTransport(handler))


def stored(conn):
    return conn.execute("SELECT count(*) FROM raw.stb_filings").fetchone()[0]


def loader():
    return f.StbFilingsLoader(delay=0, today=dt.date(2017, 5, 30))


def test_error_page_is_not_stored_and_is_fetched_again(conn):
    names = ["BNSF/bnsf_data_2017-05-24.xlsx", "UP/up_data_2017-05-24.xlsx"]
    good = sheet("2017-05-13", "2017-05-19")
    broken = client_for(names, lambda r: httpx.Response(200, content=good if "/UP/" in r.url.path else b"<html>busy</html>"))
    loader().refresh(conn, client=broken)
    assert stored(conn) == 1
    loader().refresh(conn, client=client_for(names, lambda r: httpx.Response(200, content=good)))
    assert stored(conn) == 2


def test_network_errors_do_not_abort_the_run(conn):
    names = ["BNSF/bnsf_data_2017-05-24.xlsx", "UP/up_data_2017-05-24.xlsx"]

    def respond(request):
        if "/BNSF/" in request.url.path:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, content=sheet("2017-05-13", "2017-05-19"))

    assert loader().refresh(conn, client=client_for(names, respond)).rows == 1
    assert conn.execute("SELECT count(*) FROM clean.stb_filings").fetchone()[0] == 1


def test_a_small_weekly_batch_that_all_fails_raises(conn):
    names = [f"{rr}/x_data_2017-05-24.xlsx" for rr in f.RAILROADS]
    with pytest.raises(SchemaDrift, match="5 of 5"):
        loader().refresh(conn, client=client_for(names, lambda r: httpx.Response(403)))


def test_stalled_loading_raises_even_when_nothing_errors(conn):
    names = ["UP/up_data_2017-05-24.xlsx"]
    client = client_for(names, lambda r: httpx.Response(200, content=sheet("2017-05-13", "2017-05-19")))
    with pytest.raises(SchemaDrift, match="newest readable filing"):
        f.StbFilingsLoader(delay=0, today=dt.date(2017, 8, 1)).refresh(conn, client=client)


def test_force_updates_the_view_even_if_stb_is_down(conn):
    names = ["UP/up_data_2017-05-24.xlsx"]
    loader().refresh(conn, client=client_for(names, lambda r: httpx.Response(200, content=sheet("2017-05-13", "2017-05-19"))))
    conn.execute("""UPDATE raw.stb_filings SET payload = jsonb_set(payload, '{parsed,speed}', '1')""")
    conn.execute("REFRESH MATERIALIZED VIEW clean.stb_filings")
    conn.commit()
    assert float(conn.execute("SELECT system_speed_mph FROM clean.stb_filings").fetchone()[0]) == 1.0
    down = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    with pytest.raises(httpx.HTTPStatusError):
        loader().refresh(conn, force=True, client=down)
    assert float(conn.execute("SELECT system_speed_mph FROM clean.stb_filings").fetchone()[0]) == 24.5


def test_crash_recovery_refreshes_view_when_zero_new_files_fetched(conn):
    import hashlib
    import json

    names = ["UP/up_data_2017-05-24.xlsx"]
    url = f"https://www.stb.gov/wp-content/uploads/files/rsir/{names[0]}"
    raw_bytes = sheet("2017-05-13", "2017-05-19")
    payload = f.build_payload(raw_bytes, dt.date(2017, 5, 24))
    # Simulate a prior run that committed a batch into raw.stb_filings and crashed before refreshing clean.stb_filings.
    conn.execute(
        "INSERT INTO raw.stb_filings (url, railroad, filing_date, sha256, payload) VALUES (%s,%s,%s,%s,%s)",
        (url, "UP", dt.date(2017, 5, 24), hashlib.sha256(raw_bytes).hexdigest(), json.dumps(payload, default=str)),
    )
    conn.commit()
    assert conn.execute("SELECT count(*) FROM clean.stb_filings").fetchone()[0] == 0

    res = loader().refresh(conn, client=client_for(names, lambda r: httpx.Response(500)))
    assert res.status == "skipped" and res.rows == 1
    assert conn.execute("SELECT count(*) FROM clean.stb_filings").fetchone()[0] == 1


def test_read_first_sheet_falls_back_when_calamine_raises(monkeypatch):
    import sys
    import types

    class _BrokenCalamineWorkbook:
        @staticmethod
        def from_filelike(_bio):
            raise RuntimeError("corrupt legacy xls quirk")

    fake_mod = types.SimpleNamespace(CalamineWorkbook=_BrokenCalamineWorkbook)
    monkeypatch.setitem(sys.modules, "python_calamine", fake_mod)
    rows = f.read_first_sheet(sheet("2017-05-13", "2017-05-19"))
    assert f.parse_filing(rows, dt.date(2017, 5, 24))["speed"] == 24.5
