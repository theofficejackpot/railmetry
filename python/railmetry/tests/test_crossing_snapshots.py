"""Tests for field-wise as-of crossing snapshots and crash-vs-no-crash churn audit."""
import json
from datetime import date

import pytest

from railmetry import crossings


def _load(conn, table, view, recs):
    with conn.transaction():
        conn.execute(f"TRUNCATE {table}")
        with conn.cursor() as cur, cur.copy(f"COPY {table} (payload) FROM STDIN") as cp:
            for r in recs:
                cp.write_row((json.dumps(r),))
        conn.execute(f"REFRESH MATERIALIZED VIEW {view}")
    conn.commit()


def test_fieldwise_carryforward_sentinel_same_day_closure_and_reopening(conn):
    """Covers all 6 snapshot pitfalls on synthetic crossing timelines."""
    hist = [
        # C1: full 2012 record (day=10, night=5), then 2014 railroad-only update (day=14, night omitted -> should NOT keep 2012's night=5!)
        {"crossingid": "C1", "revisiondate": "2012-05-01", "reportstatus": "Expired", "reasoncode": "14",
         "crossingclosed": "No", "crossingtype": "Public", "crossingposition": "At Grade",
         "latitude": "41.1", "longitude": "-87.1", "totaldaylightthrutrains": "10",
         "totalnighttimethrutrains": "5",
         "annualaveragedailytrafficcount": "5000", "annualaveragedailytrafficyear": "2011",
         "wdcode": "4", "trafficlane": "2", "smallestcrossingangle": "60-90"},
        {"crossingid": "C1", "revisiondate": "2014-06-01", "reportstatus": "Expired", "reasoncode": "14",
         "crossingclosed": "No", "totaldaylightthrutrains": "14", "maximumtimetablespeed": "60"},
        # Same-day tie on 2021-07-01: earlier seq has wdcode=4, later seq has wdcode=7
        {"crossingid": "C1", "revisiondate": "2021-07-01", "reportstatus": "Expired", "reasoncode": "14",
         "crossingclosed": "No", "wdcode": "4"},
        {"crossingid": "C1", "revisiondate": "2021-07-01", "reportstatus": "Expired", "reasoncode": "14",
         "crossingclosed": "No", "wdcode": "7"},
        # C2: sentinel 1970-01-01 only before 2014-12-31, then closed in 2018 (survivorship bias test)
        {"crossingid": "C2", "revisiondate": "1970-01-01", "reportstatus": "Expired", "reasoncode": "15",
         "crossingclosed": "No", "crossingtype": "Public", "crossingposition": "At Grade",
         "latitude": "41.2", "longitude": "-87.2", "wdcode": "4", "smallestcrossingangle": "60-90"},
        # C3: closed in 2013, reopened in 2019
        {"crossingid": "C3", "revisiondate": "2010-01-01", "reportstatus": "Expired", "reasoncode": "15",
         "crossingclosed": "No", "crossingtype": "Public", "crossingposition": "At Grade",
         "latitude": "41.3", "longitude": "-87.3", "wdcode": "4"},
        {"crossingid": "C3", "revisiondate": "2013-04-01", "reportstatus": "Expired", "reasoncode": "16",
         "crossingclosed": "Yes"},
        {"crossingid": "C3", "revisiondate": "2019-08-01", "reportstatus": "Expired", "reasoncode": "19",
         "crossingclosed": "No", "wdcode": "9"},
    ]
    cur = [
        # C1 current (2023): upgraded to wdcode=9 after 2015-2021 crash
        {"crossingid": "C1", "revisiondate": "2023-03-01", "reportstatus": "Current", "reasoncode": "14",
         "crossingclosed": "No", "crossingtype": "Public", "crossingposition": "At Grade",
         "latitude": "41.1", "longitude": "-87.1", "totaldaylightthrutrains": "14",
         "annualaveragedailytrafficcount": "5200", "annualaveragedailytrafficyear": "2022",
         "wdcode": "9", "gateconfiguration": "4 Quad", "trafficlane": "2", "smallestcrossingangle": "60-90"},
        # C2 current (2018): closed!
        {"crossingid": "C2", "revisiondate": "2018-09-01", "reportstatus": "Current", "reasoncode": "16",
         "crossingclosed": "Yes", "crossingtype": "Public", "crossingposition": "At Grade",
         "latitude": "41.2", "longitude": "-87.2", "wdcode": "4"},
        # C3 current (2024): still open, unchanged wdcode=9
        {"crossingid": "C3", "revisiondate": "2024-02-01", "reportstatus": "Current", "reasoncode": "14",
         "crossingclosed": "No", "crossingtype": "Public", "crossingposition": "At Grade",
         "latitude": "41.3", "longitude": "-87.3", "wdcode": "9", "smallestcrossingangle": "60-90"},
    ]
    incidents = [
        {"reportkey": "INC1", "gradecrossingid": "C1", "date": "2019-05-10"},
    ]
    _load(conn, "raw.fra_crossing_history", "clean.fra_crossing_history", hist)
    _load(conn, "raw.fra_crossing_inventory", "clean.fra_crossing_inventory", cur)
    _load(conn, "raw.fra_crossing_incidents", "clean.fra_crossing_incidents", incidents)

    counts = crossings.build_snapshots(conn)
    assert counts[date(2014, 12, 31)] == 3
    assert counts[date(2021, 12, 31)] == 3

    # C1 as of 2014-12-31: railroad partial update updated trains=14 & speed=60, carried forward AADT=5000 & lanes=2!
    r1 = conn.execute(
        "SELECT is_open, trains_per_day, aadt, aadt_year, traffic_lanes, wd_code, max_timetable_speed, only_sentinel "
        "FROM mart.crossing_snapshots WHERE as_of_date='2014-12-31' AND crossing_id='C1'"
    ).fetchone()
    assert r1 == (True, 14.0, 5000.0, 2011, 2, "4", 60.0, False)

    # C1 as of 2021-12-31: same-day tie resolved deterministically to later seq (wd_code='7'), NOT 2023's '9'
    (wd_2021,) = conn.execute(
        "SELECT wd_code FROM mart.crossing_snapshots WHERE as_of_date='2021-12-31' AND crossing_id='C1'"
    ).fetchone()
    assert wd_2021 == "7"

    # C2: open & sentinel-only as of 2014-12-31, closed as of 2021-12-31
    c2_14 = conn.execute(
        "SELECT is_open, only_sentinel, asof_revision_date FROM mart.crossing_snapshots "
        "WHERE as_of_date='2014-12-31' AND crossing_id='C2'"
    ).fetchone()
    c2_21 = conn.execute(
        "SELECT is_open, only_sentinel FROM mart.crossing_snapshots "
        "WHERE as_of_date='2021-12-31' AND crossing_id='C2'"
    ).fetchone()
    assert c2_14 == (True, True, None)
    assert c2_21 == (False, False)

    # C3: closed as of 2014-12-31, reopened as of 2021-12-31
    c3 = conn.execute(
        "SELECT as_of_date, is_open FROM mart.crossing_snapshots "
        "WHERE crossing_id='C3' AND as_of_date IN ('2014-12-31','2021-12-31') ORDER BY as_of_date"
    ).fetchall()
    assert c3 == [(date(2014, 12, 31), False), (date(2021, 12, 31), True)]

    # Churn audit: C1 (had crash in 2015-2021) changed wd_code 7->9 after 2021; C3 (no crash) kept wd_code=9
    rows = {r["field"]: r for r in crossings.run_churn_audit(conn)}
    assert rows["wd_code"]["n_rev_yes"] == 1 and rows["wd_code"]["churn_yes"] == pytest.approx(1.0)
    assert rows["wd_code"]["n_rev_no"] == 1 and rows["wd_code"]["churn_no"] == pytest.approx(0.0)
    assert rows["crossing_angle"]["churn_yes"] == pytest.approx(0.0)
