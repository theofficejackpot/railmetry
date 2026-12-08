import datetime as dt

from railmetry import linkage as L

D = dt.date(2020, 5, 1)


def pair(rail_id, crossing, dist, hour, fra_time, fatals=1, killed=1, key="R1", case=1, fra_date=D):
    return dict(year=2020, st_case=case, crash_date=D, hour=hour, minute=0, fatals=fatals,
                rail_crossing_id=rail_id, reportkey=key, crossing_id=crossing,
                incident_date=fra_date, incident_time=fra_time, users_killed=killed, dist_km=dist)


def synthetic():
    t = dt.time
    pairs = []
    for i in range(40):  # true matches: close, same day, same time, same fatals
        pairs.append(pair(f"X{i}", f"X{i}", 0.05, 14, t(14, 5), key=f"R{i}", case=i))
    for i in range(40):  # decoys near the same crossing: farther, other day or time
        pairs.append(pair(f"X{i}", f"Z{i}", 2.5, 3, t(22, 0), key=f"D{i}", case=i,
                          fra_date=D + dt.timedelta(days=1), fatals=2))
    return pairs


def test_levels_bins():
    p = pair(None, "A", 0.3, 14, dt.time(14, 30))
    assert L.levels(p) == (1, 0, 1, 1)
    assert L.levels(pair(None, "A", 0.05, None, None))[2] == 3     # missing time is its own level
    # Midnight wraparound regression: same-day 23:55 vs 00:05 is 23h50m apart (tm=2), NOT 10m!
    same_day_far = dict(pair(None, "A", 0.05, 23, dt.time(0, 5)), minute=55)
    assert L.levels(same_day_far)[2] == 2
    # Adjacent-day 23:55 vs next-day 00:05 IS 10 minutes apart (tm=0)
    adj_day_near = dict(pair(None, "A", 0.05, 23, dt.time(0, 5), fra_date=D + dt.timedelta(days=1)), minute=55)
    assert L.levels(adj_day_near)[2] == 0
    # FARS hour=24, minute=0 represents end-of-day midnight (D+1 00:00): matches D 23:55 and D+1 00:05
    fars_24_prev = dict(pair(None, "A", 0.05, 24, dt.time(23, 55), fra_date=D), minute=0)
    assert L.levels(fars_24_prev)[2] == 0
    fars_24_next = dict(pair(None, "A", 0.05, 24, dt.time(0, 5), fra_date=D + dt.timedelta(days=1)), minute=0)
    assert L.levels(fars_24_next)[2] == 0
    fars_24_same_morning = dict(pair(None, "A", 0.05, 24, dt.time(0, 5), fra_date=D), minute=0)
    assert L.levels(fars_24_same_morning)[2] == 2
    # FARS invalid/unknown clock sentinels (hour=99, minute=98, hour=24 with nonzero minute) fall back to tm=3
    assert L.levels(dict(pair(None, "A", 0.05, 99, dt.time(14, 0)), minute=0))[2] == 3
    assert L.levels(dict(pair(None, "A", 0.05, 14, dt.time(14, 0)), minute=98))[2] == 3
    assert L.levels(dict(pair(None, "A", 0.05, 24, dt.time(0, 5)), minute=15))[2] == 3


def test_evaluate_penalizes_false_links_on_labelled_crashes_missing_from_truth():
    pairs = synthetic()
    m = L.fit(pairs)
    # Add an ID-labelled crash whose true crossing is absent from FRA, falsely linked to a decoy FRA record
    bad = pair("MISSING_ID", "WRONG_ID", 0.05, 14, dt.time(14, 5), key="R_BAD", case=9999)
    ev = L.evaluate(pairs + [bad], m, threshold=0)
    assert ev["labelled_crashes"] == 40
    assert ev["linked"] == 41 and ev["correct"] == 40
    assert ev["precision"] == 40 / 41


def test_load_pairs_links_null_statecode_and_high_latitude(conn):
    import json
    # Crossing in Alaska (65N) with Form 57 row omitting statecode; FARS crash 4.93 km away (dlon=0.105 > 0.1)
    conn.execute(
        "INSERT INTO raw.fra_crossing_inventory (payload) VALUES (%s)",
        (json.dumps({"crossingid": "AK0001A", "crossingclosed": "No", "latitude": "65.0", "longitude": "-147.0"}),),
    )
    conn.execute(
        "INSERT INTO raw.fra_crossing_incidents (payload) VALUES (%s)",
        (json.dumps({
            "reportkey": "FRA_AK1", "gradecrossingid": "AK0001A", "date": "2023-06-15",
            "time": "02:00 PM", "crossinguserskilled": "1",
        }),),
    )
    conn.execute(
        "INSERT INTO raw.fars_crashes (payload) VALUES (%s)",
        (json.dumps({
            "YEAR": "2023", "ST_CASE": "101", "MONTH": "6", "DAY": "15", "HOUR": "14", "MINUTE": "5",
            "STATE": "2", "LATITUDE": "65.0", "LONGITUD": "-147.105", "FATALS": "1", "RAIL": "AK0001A",
        }),),
    )
    for mv in (
        "clean.fra_crossing_inventory", "clean.fra_crossing_incidents",
        "clean.fars_crashes", "mart.fra_fatal_crossing_incidents",
    ):
        conn.execute(f"REFRESH MATERIALIZED VIEW {mv}")
    conn.commit()
    pairs = L.load_pairs(conn, 2023, 2023)
    assert len(pairs) == 1
    assert pairs[0]["reportkey"] == "FRA_AK1" and pairs[0]["dist_km"] < 5.0


def test_fit_gives_positive_weight_to_agreement_and_negative_to_disagreement():
    m = L.fit(synthetic())
    close = pair(None, "A", 0.05, 14, dt.time(14, 0))
    far = pair(None, "A", 2.5, 3, dt.time(22, 0), fatals=2, fra_date=D + dt.timedelta(days=1))
    assert m.score(close) > 0 > m.score(far)


def test_evaluate_recovers_truth_with_id_hidden_from_scoring():
    pairs = synthetic()
    m = L.fit(pairs)
    ev = L.evaluate(pairs, m, threshold=0)
    assert ev["recall"] == 1.0 and ev["precision"] == 1.0
    assert ev["labelled_crashes"] == 40


def test_assignment_is_one_to_one():
    pairs = synthetic()
    # two FARS crashes both closest to the same FRA record: only the better one may take it
    pairs.append(pair(None, "X0", 0.2, 14, dt.time(14, 5), key="R0", case=999))
    links = L.assign(pairs, L.fit(pairs), threshold=0)
    assert len({v["reportkey"] for v in links.values()}) == len(links)


def test_unlabelled_crashes_do_not_contaminate_nonmatch_rates():
    """Candidates of crashes with no ID may be true matches, so they must not feed u."""
    t = dt.time
    labelled = synthetic()
    # 200 unlabelled crashes that look exactly like true matches
    contaminated = [pair(None, "Q%d" % i, 0.05, 14, t(14, 5), key="U%d" % i, case=1000 + i) for i in range(200)]
    clean_model = L.fit(labelled)
    dirty_model = L.fit(labelled + contaminated)
    assert dirty_model.n_nonmatch == clean_model.n_nonmatch
    assert dirty_model.weights == clean_model.weights


def test_fit_refuses_when_no_labelled_pairs():
    import pytest
    unlabelled = [pair(None, "A", 0.1, 14, dt.time(14, 0), key=f"U{i}", case=i) for i in range(50)]
    with pytest.raises(ValueError, match="labelled"):
        L.fit(unlabelled)


def test_refresh_skips_linkage_without_labelled_data(conn, monkeypatch, capsys):
    """An empty or partial database must not turn a good refresh into a failure."""
    import pytest
    from railmetry import cli
    monkeypatch.setenv("RAILMETRY_DSN", f"postgresql:///{conn.info.dbname}")
    class Stub:                      # stands in for a source the linkage is built from
        def refresh(self, conn, force=False):
            return LoadResult("stub", "skipped")

    monkeypatch.setattr(cli, "DEFAULT", ["fars_crashes"])
    monkeypatch.setattr(cli, "REGISTRY", {"fars_crashes": Stub(), "nws_forecast": Stub()})
    from railmetry.sources.base import LoadResult
    with pytest.raises(SystemExit) as exit_:
        cli.main(["refresh"])
    assert exit_.value.code == 0
    assert "SKIPPED  linkage" in capsys.readouterr().out
    # Empty mart views in MART_VIEW_DEPS are detected for crash-recovery refresh even when loaded is empty
    assert cli._unpopulated_mart_sources(conn) == {"fra_crossing_inventory", "fra_crossing_incidents"}
