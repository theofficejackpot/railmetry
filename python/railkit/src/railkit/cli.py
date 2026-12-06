import argparse
import logging
import sys

from railkit import check_sources, db
from railkit.sources import DEFAULT, REGISTRY


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="railkit")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check-sources", help="probe every upstream source (read-only)")
    sub.add_parser("migrate", help="apply SQL migrations")
    r = sub.add_parser("refresh", help="download sources into Postgres")
    r.add_argument("--source", action="append", choices=[*REGISTRY, "all"],
                   help="repeatable; default all")
    r.add_argument("--force", action="store_true", help="reload even if upstream unchanged")
    sub.add_parser("refresh-marts", help="rebuild mart.* views from clean.*")
    lk = sub.add_parser("link-fars-fra", help="FARS<->FRA record-linkage study")
    lk.add_argument("--train-end", type=int, default=2019, help="last year used to estimate weights")
    lk.add_argument("--threshold", type=float, default=0.0)
    sub.add_parser("status", help="show last refresh per source")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if a.cmd == "check-sources":
        sys.exit(1 if check_sources.run() else 0)

    with db.connect() as conn:
        if a.cmd == "migrate":
            print("applied:", db.migrate(conn) or "nothing to do")
        elif a.cmd == "refresh":
            db.migrate(conn)
            names = DEFAULT if not a.source or "all" in a.source else a.source
            failed = 0
            for n in names:
                try:
                    res = REGISTRY[n].refresh(conn, force=a.force)
                    print(f"{res.status:8} {n}: {res.rows} rows (upstream {res.version})")
                except Exception as e:
                    failed += 1
                    print(f"FAILED   {n}: {type(e).__name__}: {e}")
            db.refresh_marts(conn)
            sys.exit(1 if failed else 0)
        elif a.cmd == "refresh-marts":
            print("refreshed:", db.refresh_marts(conn))
        elif a.cmd == "link-fars-fra":
            from railkit import linkage as L
            db.migrate(conn)
            pairs = L.load_pairs(conn, 2015, 2026)
            train = [p for p in pairs if p["year"] <= a.train_end]
            test = [p for p in pairs if p["year"] > a.train_end]
            model = L.fit(train)
            print(f"weights fit on {model.n_match} true pairs / {model.n_nonmatch} non-matches "
                  f"(<= {a.train_end}); evaluating on {a.train_end + 1}+")
            conn.execute("TRUNCATE mart.fars_fra_eval")
            for t in (-4, -2, -1, 0, 0.5):
                e = L.evaluate(test, model, t)
                print(e)
                conn.execute("INSERT INTO mart.fars_fra_eval VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                             (t, e["labelled_crashes"], e["linked"], e["correct"],
                              None if e["precision"] != e["precision"] else e["precision"], e["recall"],
                              a.train_end, model.n_match, model.n_nonmatch))
            links = L.assign(pairs, model, a.threshold)
            conn.execute("TRUNCATE mart.fars_fra_links")
            for (yr, case), v in links.items():
                conn.execute("INSERT INTO mart.fars_fra_links VALUES (%s,%s,%s,%s,%s,%s)",
                             (yr, case, v["reportkey"], v["score"], v["dist_km"], L.is_true_match(v)))
            conn.commit()
            print(f"wrote {len(links)} links at threshold {a.threshold}")
        elif a.cmd == "status":
            q = ("SELECT DISTINCT ON (source) source,status,row_count,left(source_version,40),fetched_at,detail "
                 "FROM public.refresh_log ORDER BY source, id DESC")
            for row in conn.execute(q):
                print(*row, sep="  ")
