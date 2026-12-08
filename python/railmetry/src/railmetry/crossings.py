"""Point-in-time field-wise crossing snapshots and crash-vs-no-crash field-churn audit.

Full crossing revision history lives across two FRA Form 71 datasets:
  - clean.fra_crossing_history   (vhwz-raag: all Expired / superseded revisions, ordered by seq)
  - clean.fra_crossing_inventory (m2f8-22s6: the active / Current revision per crossing)

Snapshots carry forward the latest *non-null* value per field (or paired group: lat/lon,
aadt/aadt_year) as of each cutoff so partial railroad-only or state-only updates never erase
valid fields on the other side. 1970-01-01 sentinel dates are treated as unknown/earliest and
flagged via `only_sentinel`.
"""
from __future__ import annotations

import logging
import tempfile
from datetime import date

import psycopg

from railmetry.sources.base import NotReady

log = logging.getLogger("railmetry")

DEFAULT_CUTOFFS = (date(2014, 12, 31), date(2021, 12, 31))
ROLLING_CUTOFFS = (
    date(2002, 12, 31), date(2006, 12, 31), date(2008, 12, 31), date(2009, 12, 31),
    date(2010, 12, 31), date(2013, 12, 31), date(2014, 12, 31), date(2015, 12, 31),
    date(2017, 12, 31), date(2021, 12, 31), date(2025, 12, 31),
)
CURRENT_SENTINEL = date(2099, 12, 31)   # field-wise latest state as of today (for churn comparison)

_PG_TEXT_TRANS = str.maketrans({
    "\\": "\\\\",
    "\t": "\\t",
    "\n": "\\n",
    "\r": "\\r",
    "\b": "\\b",
    "\f": "\\f",
    "\v": "\\v",
})


def _pg_copy_field(v: object) -> str:
    """Format a Python value for PostgreSQL TEXT COPY (preserving empty strings vs. NULL)."""
    if v is None:
        return "\\N"
    if isinstance(v, bool):
        return "t" if v else "f"
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, str):
        return v.translate(_PG_TEXT_TRANS)
    return str(v)


# Fields audited for post-2021 churn (field_name, SQL value template using {t}, initial bucket)
AUDIT_FIELDS: list[tuple[str, str, str]] = [
    ("is_open",             "{t}.is_open::text",                         "closure"),
    ("wd_code",             "{t}.wd_code",                               "mutable"),
    ("signs_or_signals",    "{t}.signs_or_signals",                      "mutable"),
    ("gate_configuration",  "{t}.gate_configuration",                    "mutable"),
    ("whistle_ban",         "{t}.whistle_ban",                           "mutable"),
    ("illuminated",         "{t}.illuminated",                           "mutable"),
    ("channel_median",      "{t}.channel_median",                        "mutable"),
    ("trains_per_day",      "round({t}.trains_per_day::numeric, 1)::text", "exposure"),
    ("aadt",                "round({t}.aadt::numeric, 0)::text",         "exposure"),
    ("max_timetable_speed", "{t}.max_timetable_speed::text",             "medium"),
    ("main_tracks",         "{t}.main_tracks::text",                     "medium"),
    ("traffic_lanes",       "{t}.traffic_lanes::text",                   "medium"),
    ("highway_near",        "{t}.highway_near",                          "medium"),
    ("highway_speed_limit", "{t}.highway_speed_limit::text",             "medium"),
    ("development_type",    "{t}.development_type",                      "medium"),
    ("highway_paved",       "{t}.highway_paved",                         "medium"),
    ("crossing_angle",      "{t}.crossing_angle",                        "static"),
]


_SNAPSHOT_COLS = (
    "as_of_date, crossing_id, is_open, crossing_type, crossing_position, "
    "state, railroad_code, latitude, longitude, "
    "trains_per_day, day_thru_trains, night_thru_trains, switching_trains, trains_per_year, "
    "aadt, aadt_year, wd_code, signs_or_signals, gate_configuration, "
    "install_date_active_wa, whistle_ban, illuminated, channel_median, "
    "max_timetable_speed, main_tracks, crossing_angle, traffic_lanes, "
    "highway_near, highway_speed_limit, development_type, highway_paved, "
    "asof_revision_date, only_sentinel, n_revisions"
)

_STREAM_TIMELINE_SQL = """
SELECT
    crossing_id, revision_date, is_sentinel_date,
    reason_code, crossing_closed, crossing_type, crossing_position,
    state, railroad_code, latitude, longitude,
    day_thru_trains::double precision, night_thru_trains::double precision,
    switching_trains::double precision, trains_per_year,
    aadt::double precision, aadt_year, wd_code, signs_or_signals, gate_configuration,
    install_date_active_wa, whistle_ban, illuminated, channel_median,
    max_timetable_speed::double precision, main_tracks, crossing_angle, traffic_lanes,
    highway_near, highway_speed_limit::double precision, development_type, highway_paved
FROM (
    SELECT
        seq, FALSE AS is_current, crossing_id, revision_date, is_sentinel_date,
        reason_code, crossing_closed, crossing_type, crossing_position,
        state, railroad_code, latitude, longitude,
        day_thru_trains, night_thru_trains, switching_trains, trains_per_year,
        aadt, aadt_year, wd_code, signs_or_signals, gate_configuration,
        install_date_active_wa, whistle_ban, illuminated, channel_median,
        max_timetable_speed, main_tracks, crossing_angle, traffic_lanes,
        highway_near, highway_speed_limit, development_type, highway_paved
    FROM clean.fra_crossing_history
    WHERE crossing_id IS NOT NULL
      AND ((revision_date IS NOT NULL AND revision_date <= %(max_cutoff)s) OR COALESCE(is_sentinel_date, FALSE))
    UNION ALL
    SELECT
        9223372036854775807::bigint AS seq, TRUE AS is_current, crossing_id, revision_date, is_sentinel_date,
        reason_code, crossing_closed, crossing_type, crossing_position,
        state, railroad_code, latitude, longitude,
        day_thru_trains, night_thru_trains, switching_trains, trains_per_year,
        aadt, aadt_year, wd_code, signs_or_signals, gate_configuration,
        install_date_active_wa, whistle_ban, illuminated, channel_median,
        max_timetable_speed, main_tracks, crossing_angle, traffic_lanes,
        highway_near, highway_speed_limit, development_type, highway_paved
    FROM clean.fra_crossing_inventory
    WHERE crossing_id IS NOT NULL
      AND ((revision_date IS NOT NULL AND revision_date <= %(max_cutoff)s) OR COALESCE(is_sentinel_date, FALSE))
) t
ORDER BY
    crossing_id ASC,
    (revision_date IS NOT NULL) ASC,
    revision_date ASC NULLS FIRST,
    is_current ASC,
    (reason_code IN ('15','14','16','19','23')) ASC NULLS FIRST,
    seq ASC
"""


def build_snapshots(conn: psycopg.Connection,
                    cutoffs: tuple[date, ...] = (*DEFAULT_CUTOFFS, CURRENT_SENTINEL)) -> dict[date, int]:
    """Build field-wise as-of crossing snapshots for every cutoff date in a single chronological pass.

    Streams all revisions once in ascending recency order (1970-01-01 sentinels first, then
    revision_date ASC, Expired before Current, admin before substantive reason codes, seq ASC)
    and carries forward non-null fields (and paired lat/lon, aadt/aadt_year, train-count groups)
    across all requested cutoffs simultaneously, spooling TEXT COPY lines to a bounded temporary
    file and streaming into COPY inside one atomic transaction.
    """
    inv_n = conn.execute("SELECT count(*) FROM clean.fra_crossing_inventory").fetchone()[0]
    hist_n = conn.execute("SELECT count(*) FROM clean.fra_crossing_history").fetchone()[0]
    if inv_n == 0 or hist_n == 0:
        raise NotReady(f"crossing inventory ({inv_n}) and history ({hist_n}) must both be loaded")

    sorted_cutoffs = sorted(set(cutoffs))
    if not sorted_cutoffs:
        return {}
    max_cutoff = sorted_cutoffs[-1]
    counts: dict[date, int] = {c: 0 for c in sorted_cutoffs}

    conn.commit()  # end read-only implicit transaction so with conn.transaction() is top-level
    with conn.transaction():
        conn.execute("DELETE FROM mart.crossing_snapshots WHERE as_of_date = ANY(%s)", (sorted_cutoffs,))

        n_cut = len(sorted_cutoffs)

        # Spool PostgreSQL TEXT COPY lines into a 64 MB-capped temporary file so RAM stays O(1)
        # while preserving single-transaction atomicity (a single psycopg connection cannot run
        # COPY concurrently while a named server-side cursor is open).
        with tempfile.SpooledTemporaryFile(
            max_size=64 * 1024 * 1024, mode="w+", encoding="utf-8", newline=""
        ) as spool:
            # Indices into row tuple from _STREAM_TIMELINE_SQL:
            # 0:cid, 1:rev_dt, 2:is_sent, 3:reason, 4:closed, 5:ctype, 6:cpos, 7:state, 8:rr,
            # 9:lat, 10:lon, 11:day_t, 12:night_t, 13:sw_t, 14:tpy, 15:aadt, 16:aadt_yr,
            # 17:wd, 18:signs, 19:gates, 20:inst, 21:whistle, 22:illum, 23:chan,
            # 24:max_spd, 25:tracks, 26:angle, 27:lanes, 28:hwy_near, 29:hwy_spd, 30:dev, 31:paved
            def _emit(cid: str, c_idx: int, st: list, asof_rev: date | None, only_sent: bool, n_rev: int):
                day_t, night_t, sw_t = st[7], st[8], st[9]
                if day_t is not None or night_t is not None or sw_t is not None:
                    tpd = (day_t or 0.0) + (night_t or 0.0) + (sw_t or 0.0)
                else:
                    tpd = None
                cutoff = sorted_cutoffs[c_idx]
                counts[cutoff] += 1
                row = (
                    cutoff, cid, True if st[0] is None else st[0],
                    st[1], st[2], st[3], st[4], st[5], st[6],
                    tpd, day_t, night_t, sw_t, st[10],
                    st[11], st[12], st[13], st[14], st[15],
                    st[16], st[17], st[18], st[19],
                    st[20], st[21], st[22], st[23],
                    st[24], st[25], st[26], st[27],
                    asof_rev, only_sent, n_rev,
                )
                spool.write("\t".join(_pg_copy_field(v) for v in row) + "\n")

            with conn.cursor(name="xing_snap_stream") as rcur:
                rcur.itersize = 10_000
                rcur.execute(_STREAM_TIMELINE_SQL, {"max_cutoff": max_cutoff})
                cur_cid: str | None = None
                c_idx = 0
                st: list = [None] * 28
                asof_rev: date | None = None
                only_sent = True
                n_rev = 0

                for r in rcur:
                    cid = r[0]
                    rev_dt = r[1]
                    if cid != cur_cid:
                        if cur_cid is not None and n_rev > 0:
                            while c_idx < n_cut:
                                _emit(cur_cid, c_idx, st, asof_rev, only_sent, n_rev)
                                c_idx += 1
                        cur_cid = cid
                        c_idx = 0
                        st = [None] * 28
                        asof_rev = None
                        only_sent = True
                        n_rev = 0

                    # Emit any cutoffs strictly earlier than this revision's date before applying it
                    if rev_dt is not None:
                        while c_idx < n_cut and rev_dt > sorted_cutoffs[c_idx]:
                            if n_rev > 0:
                                _emit(cur_cid, c_idx, st, asof_rev, only_sent, n_rev)
                            c_idx += 1
                        if c_idx >= n_cut:
                            continue

                    n_rev += 1
                    if not r[2]:
                        only_sent = False
                    if rev_dt is not None and (asof_rev is None or rev_dt > asof_rev):
                        asof_rev = rev_dt

                    # Effective open status
                    closed_v, reason_v = r[4], r[3]
                    if closed_v == "Yes" or reason_v == "16":
                        st[0] = False
                    elif closed_v == "No" or reason_v == "19":
                        st[0] = True

                    # Single-field carry-forward
                    if r[5] is not None: st[1] = r[5]     # crossing_type
                    if r[6] is not None: st[2] = r[6]     # crossing_position
                    if r[7] is not None: st[3] = r[7]     # state
                    if r[8] is not None: st[4] = r[8]     # railroad_code
                    # Paired (lat, lon)
                    if r[9] is not None and r[10] is not None:
                        st[5] = r[9]
                        st[6] = r[10]
                    # Paired train counts
                    if r[11] is not None or r[12] is not None or r[13] is not None:
                        st[7] = r[11]
                        st[8] = r[12]
                        st[9] = r[13]
                        st[10] = r[14]
                    # Paired (aadt, aadt_year)
                    if r[15] is not None:
                        st[11] = r[15]
                        st[12] = r[16]
                    # Remaining individual fields
                    for s_i, r_i in (
                        (13, 17), (14, 18), (15, 19), (16, 20), (17, 21), (18, 22), (19, 23),
                        (20, 24), (21, 25), (22, 26), (23, 27), (24, 28), (25, 29), (26, 30), (27, 31),
                    ):
                        if r[r_i] is not None:
                            st[s_i] = r[r_i]

                if cur_cid is not None and n_rev > 0:
                    while c_idx < n_cut:
                        _emit(cur_cid, c_idx, st, asof_rev, only_sent, n_rev)
                        c_idx += 1

            spool.seek(0)
            with conn.cursor() as wcur, wcur.copy(f"COPY mart.crossing_snapshots ({_SNAPSHOT_COLS}) FROM STDIN") as cp:
                while chunk := spool.read(65536):
                    cp.write(chunk)

    for cutoff in sorted_cutoffs:
        log.info("built crossing snapshot as of %s: %d crossings", cutoff, counts[cutoff])
    return counts


def run_churn_audit(conn: psycopg.Connection,
                    train_cutoff: date = date(2014, 12, 31),
                    test_cutoff: date = date(2021, 12, 31),
                    crash_start: int = 2015,
                    crash_end: int = 2021) -> list[dict]:
    """Measure post-test_cutoff field churn split by crash vs. no-crash in [crash_start, crash_end]
    in a single SQL pass across all 17 AUDIT_FIELDS (~16x faster than 17 separate full-CTE scans).

    Denominator: public, at-grade crossings open as of `test_cutoff` that received at least one
    post-`test_cutoff` revision (so unrevised stale records do not masquerade as unchanged).
    Also computes pre-2015 vs. post-2015 null rates on the public, at-grade open population.
    """
    have = {r[0] for r in conn.execute("SELECT DISTINCT as_of_date FROM mart.crossing_snapshots")}
    need = {train_cutoff, test_cutoff, CURRENT_SENTINEL}
    if not need.issubset(have):
        raise NotReady(f"crossing snapshots missing cutoffs {sorted(need - have)}; run build-crossing-snapshots")

    # Build per-field aggregate projections once so Postgres scans paired & nulls only ONCE.
    pair_exprs: list[str] = []
    null_exprs: list[str] = []
    for idx, (field_name, expr, _bucket) in enumerate(AUDIT_FIELDS):
        if field_name == "is_open":
            comp = "TRUE"
            chg = "a.is_open IS DISTINCT FROM b.is_open"
        else:
            comp = f"a.{field_name} IS NOT NULL AND b.{field_name} IS NOT NULL"
            chg = f"({expr.format(t='a')}) IS DISTINCT FROM ({expr.format(t='b')})"
        pair_exprs.append(
            f"count(*) FILTER (WHERE NOT had_crash AND ({comp}))::int AS r0_{idx}, "
            f"count(*) FILTER (WHERE NOT had_crash AND ({comp}) AND ({chg}))::int AS c0_{idx}, "
            f"count(*) FILTER (WHERE had_crash AND ({comp}))::int AS r1_{idx}, "
            f"count(*) FILTER (WHERE had_crash AND ({comp}) AND ({chg}))::int AS c1_{idx}"
        )
        null_exprs.append(
            f"avg((({field_name}) IS NULL)::int) FILTER (WHERE as_of_date = %(train_cutoff)s)::double precision AS np_{idx}, "
            f"avg((({field_name}) IS NULL)::int) FILTER (WHERE as_of_date = %(test_cutoff)s)::double precision AS nq_{idx}"
        )

    conn.commit()  # end read-only implicit transaction so with conn.transaction() is top-level
    results: list[dict] = []
    with conn.transaction():
        conn.execute("TRUNCATE mart.crossing_churn_audit")
        params = {
            "train_cutoff": train_cutoff,
            "test_cutoff": test_cutoff,
            "cur_cutoff": CURRENT_SENTINEL,
            "crash_start_dt": date(crash_start, 1, 1),
            "crash_end_excl": date(crash_end + 1, 1, 1),
        }
        pair_row = conn.execute(
            f"""
            WITH post_revised AS (
                SELECT crossing_id FROM clean.fra_crossing_history WHERE revision_date > %(test_cutoff)s
                UNION
                SELECT crossing_id FROM clean.fra_crossing_inventory WHERE revision_date > %(test_cutoff)s
            ),
            crashed AS (
                SELECT DISTINCT crossing_id
                FROM clean.fra_crossing_incidents
                WHERE crossing_id IS NOT NULL
                  AND incident_date >= %(crash_start_dt)s AND incident_date < %(crash_end_excl)s
            ),
            paired AS (
                SELECT a.*, (c.crossing_id IS NOT NULL) AS had_crash
                FROM mart.crossing_snapshots a
                JOIN post_revised r ON r.crossing_id = a.crossing_id
                LEFT JOIN crashed c ON c.crossing_id = a.crossing_id
                WHERE a.as_of_date = %(test_cutoff)s
                  AND a.is_open
                  AND a.crossing_type = 'Public'
                  AND a.crossing_position = 'At Grade'
            )
            SELECT {", ".join(pair_exprs)}
            FROM paired a
            JOIN mart.crossing_snapshots b
              ON b.crossing_id = a.crossing_id AND b.as_of_date = %(cur_cutoff)s
            """,
            params,
        ).fetchone()

        null_row = conn.execute(
            f"""
            SELECT {", ".join(null_exprs)}
            FROM mart.crossing_snapshots
            WHERE as_of_date IN (%(train_cutoff)s, %(test_cutoff)s)
              AND is_open
              AND crossing_type = 'Public'
              AND crossing_position = 'At Grade'
            """,
            params,
        ).fetchone()

        for idx, (field_name, _expr, bucket) in enumerate(AUDIT_FIELDS):
            n_rev_no = pair_row[4 * idx]
            n_chg_no = pair_row[4 * idx + 1]
            n_rev_yes = pair_row[4 * idx + 2]
            n_chg_yes = pair_row[4 * idx + 3]
            null_pre = null_row[2 * idx]
            null_post = null_row[2 * idx + 1]
            c_no = (n_chg_no / n_rev_no) if n_rev_no else None
            c_yes = (n_chg_yes / n_rev_yes) if n_rev_yes else None
            ratio = (c_yes / c_no) if (c_yes is not None and c_no and c_no > 0) else None
            conn.execute(
                """
                INSERT INTO mart.crossing_churn_audit (
                    field_name, bucket,
                    n_revised_no_crash, n_changed_no_crash, churn_no_crash,
                    n_revised_after_crash, n_changed_after_crash, churn_after_crash,
                    churn_ratio, null_rate_pre2015, null_rate_post2015
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                (field_name, bucket, n_rev_no, n_chg_no, c_no, n_rev_yes, n_chg_yes, c_yes,
                 ratio, null_pre, null_post),
            )
            results.append({
                "field": field_name, "bucket": bucket,
                "n_rev_no": n_rev_no, "churn_no": c_no,
                "n_rev_yes": n_rev_yes, "churn_yes": c_yes,
                "ratio": ratio, "null_pre2015": null_pre, "null_post2015": null_post,
            })
    return results
