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
