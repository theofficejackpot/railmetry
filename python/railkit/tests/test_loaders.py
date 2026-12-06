import json
from pathlib import Path

import pytest

from railkit import db
from railkit.sources import REGISTRY
from railkit.sources.base import SchemaDrift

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
    assert detail and "duplicate" in detail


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
    from railkit.sources import socrata

    calls = []
    def handler(request):
        calls.append(1)
        return httpx.Response(404)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    ld = REGISTRY["fra_accidents"]
    with pytest.raises(httpx.HTTPStatusError):
        ld._get(client, "https://data.transportation.gov/resource/nope.json")
    assert len(calls) == 1
