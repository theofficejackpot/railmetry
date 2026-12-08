"""Record linkage between FARS crashes and FRA Form 57 fatal crossing incidents.

The two federal systems share no reliable key. We link on date, clock time, location and fatality
count with a Fellegi-Sunter model: each field comparison falls into an agreement level, and each
level has a log-likelihood weight log2(m/u), where m = P(level | true match) and
u = P(level | non-match among candidates). Weights are summed into a match score.

Ground truth: when FARS codes the FRA crossing ID (RAIL field), that pair is a verified match.
We (1) estimate m and u on early years' ID-labelled crashes with the ID *hidden from the model*,
(2) evaluate on later, held-out years, (3) apply to the crashes that carry no ID.
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field

from railmetry.sources.base import NotReady

CAND_SQL = """
SELECT f.year, f.st_case, f.crash_date, f.hour, f.minute, f.fatals, f.rail_crossing_id,
       i.reportkey, i.crossing_id, i.incident_date, i.incident_time, i.users_killed,
       2*6371*asin(sqrt(
           power(sin(radians(i.latitude - f.latitude)/2), 2) +
           cos(radians(f.latitude))*cos(radians(i.latitude))*power(sin(radians(i.longitude - f.longitude)/2), 2)
       )) AS dist_km
FROM clean.fars_crashes f
JOIN mart.fra_fatal_crossing_incidents i
  ON i.incident_date BETWEEN f.crash_date - 1 AND f.crash_date + 1

-- No state join: recent Form 57 rows often omit statecode; the location box already constrains state.
WHERE f.latitude IS NOT NULL
  AND abs(i.latitude - f.latitude) < {box} AND abs(i.longitude - f.longitude) < {box}
  AND f.year BETWEEN {y0} AND {y1}
"""

Pair = dict  # row dict from CAND_SQL
MIN_LABELLED = 10  # refuse to fit weights from fewer labelled pairs than this


def levels(p: Pair) -> tuple:
    d = p["dist_km"]
    dist = 0 if d <= 0.1 else 1 if d <= 0.5 else 2 if d <= 1.5 else 3
    day = int(p["crash_date"] != p["incident_date"])
    if p["hour"] is None or p["incident_time"] is None:
        tm = 3
    else:
        fars_min = p["hour"] * 60 + (p["minute"] or 0)
        fra_min = p["incident_time"].hour * 60 + p["incident_time"].minute
        diff = abs(fars_min - fra_min)
        diff = min(diff, 1440 - diff)
        tm = 0 if diff <= 10 else 1 if diff <= 60 else 2
    fat = int(p["fatals"] == p["users_killed"])
    return (dist, day, tm, fat)


def is_true_match(p: Pair) -> bool:
    return p["rail_crossing_id"] is not None and p["rail_crossing_id"] == p["crossing_id"]


@dataclass
class FSModel:
    weights: list = field(default_factory=list)       # per field: {level: weight}
    n_match: int = 0
    n_nonmatch: int = 0

    def score(self, p: Pair) -> float:
        return sum(self.weights[i].get(l, 0.0) for i, l in enumerate(levels(p)))


def fit(pairs: list[Pair], n_fields: int = 4, alpha: float = 0.5) -> FSModel:
    """Estimate m/u from ID-labelled crashes only (Laplace smoothing alpha).

    Only crashes whose FARS record carries a crossing ID contribute: their true partner is known,
    so every OTHER candidate for the same crash is a certain non-match. Candidates of crashes with
    no ID are excluded because some of them are true matches (that is the point of the study);
    counting them as non-matches would inflate u at high-agreement levels and shrink the weights.
    Caveat: ID-coded crashes may be easier than the rest, so m may be optimistic for them.
    """
    pairs = [p for p in pairs if p["rail_crossing_id"] is not None]
    n_true = sum(is_true_match(p) for p in pairs)
    if n_true < MIN_LABELLED or len(pairs) - n_true < MIN_LABELLED:
        raise NotReady(
            f"need at least {MIN_LABELLED} labelled true and non-match pairs to estimate weights; "
            f"got {n_true} true / {len(pairs) - n_true} non-match. Widen the training years.")
    m = [defaultdict(float) for _ in range(n_fields)]
    u = [defaultdict(float) for _ in range(n_fields)]
    nm = nu = 0
    for p in pairs:
        tgt = m if is_true_match(p) else u
        for i, l in enumerate(levels(p)):
            tgt[i][l] += 1
        nm += is_true_match(p); nu += not is_true_match(p)
    model = FSModel(n_match=nm, n_nonmatch=nu)
    for i in range(n_fields):
        lv = set(m[i]) | set(u[i])
        w = {}
        for l in lv:
            pm = (m[i][l] + alpha) / (nm + alpha * len(lv))
            pu = (u[i][l] + alpha) / (nu + alpha * len(lv))
            w[l] = math.log2(pm / pu)
        model.weights.append(w)
    return model


def assign(pairs: list[Pair], model: FSModel, threshold: float) -> dict:
    """Greedy one-to-one assignment by descending score. Returns {(year, st_case): pair+score}."""
    scored = sorted(((model.score(p), p) for p in pairs), key=lambda t: -t[0])
    used_fars, used_fra, out = set(), set(), {}
    for s, p in scored:
        if s < threshold:
            break
        k = (p["year"], p["st_case"])
        if k in used_fars or p["reportkey"] in used_fra:
            continue
        used_fars.add(k); used_fra.add(p["reportkey"])
        out[k] = dict(p, score=s)
    return out


def evaluate(pairs: list[Pair], model: FSModel, threshold: float) -> dict:
    """Precision/recall on ID-labelled FARS crashes whose true FRA record is among the candidates."""
    truth = {(p["year"], p["st_case"]): p["reportkey"] for p in pairs if is_true_match(p)}
    links = assign(pairs, model, threshold)
    labelled_links = {k: v for k, v in links.items() if k in truth}
    correct = sum(1 for k, v in labelled_links.items() if v["reportkey"] == truth[k])
    return {
        "threshold": threshold,
        "labelled_crashes": len(truth),
        "linked": len(labelled_links),
        "correct": correct,
        "precision": correct / len(labelled_links) if labelled_links else float("nan"),
        "recall": correct / len(truth) if truth else float("nan"),
    }


def load_pairs(conn, y0: int, y1: int, box_deg: float = 0.1) -> list[Pair]:
    cur = conn.execute(CAND_SQL.format(box=box_deg, y0=y0, y1=y1))
    cols = [c.name for c in cur.description]
    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    return [r for r in rows if r["dist_km"] <= 5.0]


def run(conn, train_end: int = 2019, threshold: float = -2.0, report=print) -> int:
    """Fit, evaluate and write the links and evaluation tables. Returns the number of links.

    Raises ValueError, leaving the tables untouched, when there is not enough ID-labelled data
    to fit the weights or to evaluate them on later years.
    """
    pairs = load_pairs(conn, 2015, 2026)
    train = [p for p in pairs if p["year"] <= train_end]
    test = [p for p in pairs if p["year"] > train_end]
    model = fit(train)
    if not any(is_true_match(p) for p in test):
        raise NotReady(f"no labelled crashes after {train_end} to evaluate on")
    report(f"weights fit on {model.n_match} true pairs / {model.n_nonmatch} non-matches "
           f"(<= {train_end}); evaluating on {train_end + 1}+")
    conn.execute("TRUNCATE mart.fars_fra_eval")
    for t in (-4, -2, -1, 0, 0.5):
        e = evaluate(test, model, t)
        report(e)
        conn.execute("INSERT INTO mart.fars_fra_eval VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                     (t, e["labelled_crashes"], e["linked"], e["correct"],
                      None if e["precision"] != e["precision"] else e["precision"], e["recall"],
                      train_end, model.n_match, model.n_nonmatch))
    links = assign(pairs, model, threshold)
    conn.execute("TRUNCATE mart.fars_fra_links")
    for (yr, case), v in links.items():
        conn.execute("INSERT INTO mart.fars_fra_links VALUES (%s,%s,%s,%s,%s,%s)",
                     (yr, case, v["reportkey"], v["score"], v["dist_km"], is_true_match(v)))
    conn.commit()
    return len(links)
