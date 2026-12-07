import json
from pathlib import Path

import pytest

from railmetry import db
from railmetry.sources import REGISTRY
from railmetry.sources.base import SchemaDrift

FIX = Path(__file__).parent / "fixtures"


def fixture_loader(name, fixture, version="v1"):
    """Real loader config with network replaced by a fixture file."""
    base = REGISTRY[name]
    cls = type(base)
    obj = cls.__new__(cls)
    obj.__dict__.update(base.__dict__)
    records = json.loads((FIX / fixture).read_text())
    obj.upstream_version = lambda client: version
    obj.fetch = lambda client: iter(records)
    return obj, records


def test_migrations_idempotent(conn):
    assert db.migrate(conn) == []


def test_fra_accidents_load_and_typing(conn):
    ld, recs = fixture_loader("fra_accidents", "fra_accidents.json")
    res = ld.refresh(conn, client=object())
    assert res.status == "loaded" and res.rows == len(recs)
    n, mindate = conn.execute("SELECT count(*), min(accident_date) FROM clean.fra_accidents").fetchone()
    assert n == len(recs) and mindate is not None
    # typed numerics come back as numbers, not strings
    (cost,) = conn.execute("SELECT max(total_damage_usd) FROM clean.fra_accidents").fetchone()
    assert cost is None or float(cost) >= 0


def test_unchanged_upstream_is_skipped(conn):
    ld, _ = fixture_loader("fra_accidents", "fra_accidents.json")
    assert ld.refresh(conn, client=object()).status == "loaded"
    assert ld.refresh(conn, client=object()).status == "skipped"
    assert ld.refresh(conn, force=True, client=object()).status == "loaded"
    statuses = [r[0] for r in conn.execute("SELECT status FROM refresh_log ORDER BY id")]
    assert statuses == ["loaded", "skipped", "loaded"]


def test_stb_load_dedupes_amended_rows(conn):
    ld, recs = fixture_loader("stb_ep724", "stb_ep724.json")
    dup = dict(recs[0], fact_value_analytics=999.0)       # same key, restated value
    ld.fetch = lambda client: iter(recs + [dup])
    ld.refresh(conn, client=object())
    (n,) = conn.execute("SELECT count(*) FROM clean.stb_ep724").fetchone()
    assert n <= len(recs)  # unique on (railroad, measure, sub_measure, week)
    # The portal has no amendment flag, so the collapse is surfaced as a warning, not hidden.
    (detail,) = conn.execute("SELECT detail FROM refresh_log WHERE status='loaded' ORDER BY id DESC LIMIT 1").fetchone()
    assert detail and "share a" in detail


def test_schema_drift_fails_loudly_and_keeps_old_data(conn):
    ld, recs = fixture_loader("fra_accidents", "fra_accidents.json")
    ld.refresh(conn, client=object())
    bad = [{k: v for k, v in r.items() if k != "reportkey"} for r in recs]
    ld.fetch = lambda client: iter(bad)
    with pytest.raises(SchemaDrift):
        ld.refresh(conn, force=True, client=object())
    assert conn.execute("SELECT count(*) FROM raw.fra_accidents").fetchone()[0] == len(recs)
    assert conn.execute("SELECT status FROM refresh_log ORDER BY id DESC LIMIT 1").fetchone()[0] == "failed"


def test_truncated_pull_refused(conn):
    ld, recs = fixture_loader("fra_accidents", "fra_accidents.json")
    ld.refresh(conn, client=object())
    ld.fetch = lambda client: iter(recs[:2])
    with pytest.raises(SchemaDrift):
        ld.refresh(conn, force=True, client=object())


def test_crossing_inventory_tolerates_prose_in_numeric_columns(conn):
    """Regression: FRA sometimes puts text like 'One or More  Movement Per Day' in numeric fields."""
    recs = [
        {"crossingid": "000001A", "crossingclosed": "No", "latitude": "41.5", "longitude": "-87.6",
         "totaldaylightthrutrains": "4", "movementsperday": "One or More  Movement Per Day",
         "annualaveragedailytrafficcount": "1200", "annualaveragedailytrafficyear": "1970",
         "revisiondate": "1970-01-01T00:00:00.000"},
        {"crossingid": "000002B", "crossingclosed": "Yes"},
    ]
    ld = REGISTRY["fra_crossing_inventory"]
    obj = type(ld).__new__(type(ld)); obj.__dict__.update(ld.__dict__)
    obj.upstream_version = lambda c: "v1"; obj.fetch = lambda c: iter(recs)
    obj.refresh(conn, client=object())
    row = conn.execute("SELECT is_open, movements_per_day, aadt, aadt_year, revision_date, day_thru_trains "
                       "FROM clean.fra_crossing_inventory WHERE crossing_id='000001A'").fetchone()
    assert row == (True, None, 1200, None, None, 4)
    assert conn.execute("SELECT count(*) FROM clean.fra_crossing_inventory WHERE is_open").fetchone()[0] == 1


def test_junk_in_numeric_fields_does_not_abort_accident_or_incident_views(conn):
    """Regression: every clean view must tolerate prose / floats in numeric-looking fields."""
    recs = json.loads((FIX / "fra_accidents.json").read_text())
    recs[0] = dict(recs[0], hazmatcars="See narrative", totaldamagecost="n/a", year="1.0")
    ld = REGISTRY["fra_accidents"]
    obj = type(ld).__new__(type(ld)); obj.__dict__.update(ld.__dict__)
    obj.upstream_version = lambda c: "v1"; obj.fetch = lambda c: iter(recs)
    assert obj.refresh(conn, client=object()).status == "loaded"
    row = conn.execute("SELECT hazmat_cars, total_damage_usd, year FROM clean.fra_accidents "
                       "WHERE reportkey=%s", (recs[0]["reportkey"],)).fetchone()
    assert row == (None, None, 1)


def test_required_field_absent_from_first_row_is_not_false_drift(conn):
    """Socrata omits nulls: the schema check must look across many rows, not just row 1."""
    ld, recs = fixture_loader("fra_accidents", "fra_accidents.json")
    recs[0] = {k: v for k, v in recs[0].items() if k != "reportingrailroadcode"}
    ld.fetch = lambda client: iter(recs)
    assert ld.refresh(conn, client=object()).status == "loaded"


def test_socrata_does_not_retry_permanent_errors():
    import httpx
    from railmetry.sources import socrata

    calls = []
    def handler(request):
        calls.append(1)
        return httpx.Response(404)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    ld = REGISTRY["fra_accidents"]
    with pytest.raises(httpx.HTTPStatusError):
        ld._get(client, "https://data.transportation.gov/resource/nope.json")
    assert len(calls) == 1


def test_try_int_rejects_fractions_and_junk(conn):
    got = conn.execute("SELECT try_int('1.0'), try_int('0.6'), try_int('2.5'), try_int('abc'), try_int(''), try_int('7')").fetchone()
    assert got == (1, None, None, None, None, 7)


def test_fars_view_drops_crashes_without_a_usable_date(conn):
    rec = lambda m, d: {"ST_CASE": "1", "YEAR": "2023", "MONTH": m, "DAY": d, "HOUR": "1", "MINUTE": "1",
                        "STATE": "6", "LATITUDE": "34.0", "LONGITUD": "-118.0", "FATALS": "1", "RAIL": "0000000"}
    ld = REGISTRY["fars_crashes"]
    obj = type(ld).__new__(type(ld)); obj.__dict__.update(ld.__dict__)
    obj.upstream_version = lambda c: "v1"
    obj.fetch = lambda c: iter([rec("5", "17"), rec("99", "99"), rec("2", "30")])   # unknown, impossible dates
    obj.refresh(conn, client=object())
    assert conn.execute("SELECT count(*) FROM clean.fars_crashes").fetchone()[0] == 1


def test_post_check_failure_does_not_turn_a_good_load_into_a_failure(conn):
    ld, recs = fixture_loader("fra_accidents", "fra_accidents.json")
    def boom(c): raise RuntimeError("check exploded")
    ld.post_check = boom
    assert ld.refresh(conn, client=object()).status == "loaded"
    status, detail = conn.execute("SELECT status, detail FROM refresh_log ORDER BY id DESC LIMIT 1").fetchone()
    assert status == "loaded" and "could not run" in detail


def test_stb_warns_separately_for_undated_rows(conn):
    ld, recs = fixture_loader("stb_ep724", "stb_ep724.json")
    bad = dict(recs[0], report_period_start_date_analytics="not a date")
    ld.fetch = lambda client: iter(recs + [bad])
    ld.refresh(conn, client=object())
    (detail,) = conn.execute("SELECT detail FROM refresh_log WHERE status='loaded' ORDER BY id DESC LIMIT 1").fetchone()
    assert "unparseable week start" in detail


def test_socrata_final_retryable_failure_is_a_real_http_error():
    import httpx
    calls = []
    def handler(request):
        calls.append(1)
        return httpx.Response(503)
    ld = REGISTRY["fra_accidents"]
    import railmetry.sources.socrata as soc
    orig, soc.time.sleep = soc.time.sleep, lambda s: None
    try:
        with pytest.raises(httpx.HTTPStatusError):
            ld._get(httpx.Client(transport=httpx.MockTransport(handler)), "https://x.test/r.json")
    finally:
        soc.time.sleep = orig
    assert len(calls) == 5


def test_socrata_basic_auth_from_env(monkeypatch):
    import base64
    import httpx

    seen = []
    def handler(request):
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json=[])
    monkeypatch.setenv("SOCRATA_API_KEY", "key123")
    monkeypatch.setenv("SOCRATA_API_SECRET", "sec456")
    ld = REGISTRY["fra_accidents"]
    ld._get(httpx.Client(transport=httpx.MockTransport(handler)), "https://x.test/r.json")
    expected = "Basic " + base64.b64encode(b"key123:sec456").decode()
    assert seen == [expected]


def test_crossing_history_load_sentinel_and_provenance(conn):
    recs = [
        {"crossingid": "000001A", "revisiondate": "1970-01-01", "reportstatus": "Expired",
         "reasoncode": "15", "reasondescription": "New Crossing", "crossingclosed": "No",
         "crossingtype": "Public", "crossingposition": "At Grade", "wdcode": "4",
         "maximumtimetablespeed": "45", "numberofmaintracks": "1"},
        {"crossingid": "000001A", "revisiondate": "2019-06-15", "reportstatus": "Expired",
         "reasoncode": "14", "reasondescription": "Change in Data", "crossingclosed": "No",
         "crossingtype": "Public", "crossingposition": "At Grade", "wdcode": "9",
         "gateconfiguration": "2 Quad", "annualaveragedailytrafficcount": "3500",
         "annualaveragedailytrafficyear": "2018"},
    ]
    ld = REGISTRY["fra_crossing_history"]
    obj = type(ld).__new__(type(ld)); obj.__dict__.update(ld.__dict__)
    obj.upstream_version = lambda c: "v1"; obj.fetch = lambda c: iter(recs)
    res = obj.refresh(conn, client=object())
    assert res.status == "loaded" and res.rows == 2
    rows = conn.execute(
        "SELECT seq, revision_date, is_sentinel_date, wd_code, max_timetable_speed, main_tracks, aadt, aadt_year "
        "FROM clean.fra_crossing_history ORDER BY seq"
    ).fetchall()
    assert len(rows) == 2
    assert rows[0][1] is None and rows[0][2] is True and rows[0][3] == "4" and rows[0][4] == 45 and rows[0][5] == 1
    assert str(rows[1][1]) == "2019-06-15" and rows[1][2] is False and rows[1][3] == "9" and rows[1][6] == 3500 and rows[1][7] == 2018
    (detail,) = conn.execute(
        "SELECT detail FROM refresh_log WHERE source='fra_crossing_history' AND status='loaded' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert detail and "select(" in detail and "wdcode" in detail and "shards(" in detail


def test_socrata_shards_iterate_all_clauses():
    import httpx
    from railmetry.sources.socrata import SocrataLoader

    seen_where = []
    def handler(request):
        seen_where.append(request.url.params.get("$where"))
        return httpx.Response(200, json=[{"id": len(seen_where)}])

    ld = SocrataLoader(
        name="t", dataset_id="xxxx-xxxx", raw_table="raw.x", clean_view="clean.x",
        required_fields={"id"}, page_size=10, where="a=1", shards=["b<'5'", "b>='5'"],
    )
    rows = list(ld.fetch(httpx.Client(transport=httpx.MockTransport(handler))))
    assert len(rows) == 2
    assert seen_where == ["(a=1) AND (b<'5')", "(a=1) AND (b>='5')"]
