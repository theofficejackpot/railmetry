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
from datetime import date

import psycopg

from railmetry.sources.base import NotReady

log = logging.getLogger("railmetry")

DEFAULT_CUTOFFS = (date(2014, 12, 31), date(2021, 12, 31))
ROLLING_CUTOFFS = (
    date(2002, 12, 31), date(2006, 12, 31), date(2008, 12, 31), date(2009, 12, 31),
    date(2010, 12, 31), date(2013, 12, 31), date(2014, 12, 31), date(2015, 12, 31),
    date(2017, 12, 31), date(2021, 12, 31),
)
CURRENT_SENTINEL = date(2099, 12, 31)   # field-wise latest state as of today (for churn comparison)

# Deterministic recency order within a crossing_id:
#   1. real revision_date ahead of 1970-01-01 sentinel (revision_date IS NULL)
#   2. newest revision_date first
#   3. Current (m2f8-22s6) ahead of Expired (vhwz-raag) on same day
#   4. substantive revisions (New/Change/Close/Re-Open/Quiet Zone) ahead of Date Change / Admin
#   5. latest upstream Socrata :id sequence
_RECENCY = (
    "(revision_date IS NULL) ASC, "
    "revision_date DESC NULLS LAST, "
    "is_current DESC, "
    "(reason_code IN ('15','14','16','19','23')) DESC NULLS LAST, "
    "seq DESC"
)

_TIMELINE_CTE = """
WITH timeline AS (
    SELECT
        seq, FALSE AS is_current, crossing_id, revision_date, is_sentinel_date,
        reason_code, is_open, crossing_closed, crossing_type, crossing_position,
        state, railroad_code, latitude, longitude,
        day_thru_trains, night_thru_trains, switching_trains, trains_per_year,
        aadt, aadt_year, wd_code, signs_or_signals, gate_configuration,
        install_date_active_wa, whistle_ban, illuminated, channel_median,
        max_timetable_speed, main_tracks, crossing_angle, traffic_lanes,
        highway_near, highway_speed_limit, development_type, highway_paved
    FROM clean.fra_crossing_history
    WHERE crossing_id IS NOT NULL
      AND ((revision_date IS NOT NULL AND revision_date <= %(cutoff)s) OR is_sentinel_date)
    UNION ALL
    SELECT
        9223372036854775807::bigint AS seq, TRUE AS is_current, crossing_id, revision_date, is_sentinel_date,
        reason_code, is_open, crossing_closed, crossing_type, crossing_position,
        state, railroad_code, latitude, longitude,
        day_thru_trains, night_thru_trains, switching_trains, trains_per_year,
        aadt, aadt_year, wd_code, signs_or_signals, gate_configuration,
        install_date_active_wa, whistle_ban, illuminated, channel_median,
        max_timetable_speed, main_tracks, crossing_angle, traffic_lanes,
        highway_near, highway_speed_limit, development_type, highway_paved
    FROM clean.fra_crossing_inventory
    WHERE crossing_id IS NOT NULL
      AND ((revision_date IS NOT NULL AND revision_date <= %(cutoff)s) OR is_sentinel_date)
)
"""


def _latest(col: str, where: str | None = None) -> str:
    cond = where or f"{col} IS NOT NULL"
    return f"(array_agg({col} ORDER BY {_RECENCY}) FILTER (WHERE {cond}))[1]"


def _snapshot_sql() -> str:
    # Carry paired fields together from the same revision so values never mix across years:
    #   - (latitude, longitude) from the latest revision having both coordinates
    #   - (aadt, aadt_year) from the latest revision having aadt
    #   - (day/night/switching trains, trains_per_year) from the latest revision having any train count
    lat_cond = "latitude IS NOT NULL AND longitude IS NOT NULL"
    aadt_cond = "aadt IS NOT NULL"
    train_cond = (
        "day_thru_trains IS NOT NULL OR night_thru_trains IS NOT NULL OR switching_trains IS NOT NULL"
    )
    eff_open = (
        "CASE WHEN crossing_closed = 'Yes' OR reason_code = '16' THEN FALSE "
        "WHEN crossing_closed = 'No' OR reason_code = '19' THEN TRUE ELSE NULL END"
    )
    open_expr = f"COALESCE({_latest(eff_open, f'({eff_open}) IS NOT NULL')}, TRUE)"
    day_e = _latest("day_thru_trains", train_cond)
    night_e = _latest("night_thru_trains", train_cond)
    sw_e = _latest("switching_trains", train_cond)
    return f"""
INSERT INTO mart.crossing_snapshots (
    as_of_date, crossing_id, is_open, crossing_type, crossing_position,
    state, railroad_code, latitude, longitude,
    trains_per_day, day_thru_trains, night_thru_trains, switching_trains, trains_per_year,
    aadt, aadt_year, wd_code, signs_or_signals, gate_configuration,
    install_date_active_wa, whistle_ban, illuminated, channel_median,
    max_timetable_speed, main_tracks, crossing_angle, traffic_lanes,
    highway_near, highway_speed_limit, development_type, highway_paved,
    asof_revision_date, only_sentinel, n_revisions
)
{_TIMELINE_CTE},
agg AS (
    SELECT
        %(cutoff)s::date                                                AS as_of_date,
        crossing_id,
        {open_expr}                                                     AS is_open,
        {_latest('crossing_type')}                                      AS crossing_type,
        {_latest('crossing_position')}                                  AS crossing_position,
        {_latest('state')}                                              AS state,
        {_latest('railroad_code')}                                      AS railroad_code,
        {_latest('latitude', lat_cond)}                                 AS latitude,
        {_latest('longitude', lat_cond)}                                AS longitude,
        {day_e}::double precision                                       AS day_thru_trains,
        {night_e}::double precision                                     AS night_thru_trains,
        {sw_e}::double precision                                        AS switching_trains,
        {_latest('trains_per_year', train_cond)}                        AS trains_per_year,
        {_latest('aadt', aadt_cond)}::double precision                  AS aadt,
        {_latest('aadt_year', aadt_cond)}                               AS aadt_year,
        {_latest('wd_code')}                                            AS wd_code,
        {_latest('signs_or_signals')}                                   AS signs_or_signals,
        {_latest('gate_configuration')}                                 AS gate_configuration,
        {_latest('install_date_active_wa')}                             AS install_date_active_wa,
        {_latest('whistle_ban')}                                        AS whistle_ban,
        {_latest('illuminated')}                                        AS illuminated,
        {_latest('channel_median')}                                     AS channel_median,
        {_latest('max_timetable_speed')}::double precision              AS max_timetable_speed,
        {_latest('main_tracks')}                                        AS main_tracks,
        {_latest('crossing_angle')}                                     AS crossing_angle,
        {_latest('traffic_lanes')}                                      AS traffic_lanes,
        {_latest('highway_near')}                                       AS highway_near,
        {_latest('highway_speed_limit')}::double precision              AS highway_speed_limit,
        {_latest('development_type')}                                   AS development_type,
        {_latest('highway_paved')}                                      AS highway_paved,
        max(revision_date)                                              AS asof_revision_date,
        bool_and(COALESCE(is_sentinel_date, FALSE))                     AS only_sentinel,
        count(*)::int                                                   AS n_revisions
    FROM timeline
    GROUP BY crossing_id
)
SELECT
    as_of_date, crossing_id, is_open, crossing_type, crossing_position,
    state, railroad_code, latitude, longitude,
    CASE WHEN day_thru_trains IS NOT NULL OR night_thru_trains IS NOT NULL OR switching_trains IS NOT NULL
         THEN COALESCE(day_thru_trains, 0) + COALESCE(night_thru_trains, 0) + COALESCE(switching_trains, 0)
    END AS trains_per_day,
    day_thru_trains, night_thru_trains, switching_trains, trains_per_year,
    aadt, aadt_year, wd_code, signs_or_signals, gate_configuration,
    install_date_active_wa, whistle_ban, illuminated, channel_median,
    max_timetable_speed, main_tracks, crossing_angle, traffic_lanes,
    highway_near, highway_speed_limit, development_type, highway_paved,
    asof_revision_date, only_sentinel, n_revisions
FROM agg
"""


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


def build_snapshots(conn: psycopg.Connection,
                    cutoffs: tuple[date, ...] = (*DEFAULT_CUTOFFS, CURRENT_SENTINEL)) -> dict[date, int]:
    """Build field-wise as-of crossing snapshots for every cutoff date."""
    inv_n = conn.execute("SELECT count(*) FROM clean.fra_crossing_inventory").fetchone()[0]
    hist_n = conn.execute("SELECT count(*) FROM clean.fra_crossing_history").fetchone()[0]
    if inv_n == 0 or hist_n == 0:
        raise NotReady(f"crossing inventory ({inv_n}) and history ({hist_n}) must both be loaded")

    conn.commit()  # end read-only implicit transaction so with conn.transaction() is top-level
    counts: dict[date, int] = {}
    sql = _snapshot_sql()
    with conn.transaction():
        for cutoff in cutoffs:
            conn.execute("DELETE FROM mart.crossing_snapshots WHERE as_of_date = %s", (cutoff,))
            cur = conn.execute(sql, {"cutoff": cutoff})
            counts[cutoff] = cur.rowcount
            log.info("built crossing snapshot as of %s: %d crossings", cutoff, cur.rowcount)
    return counts


def run_churn_audit(conn: psycopg.Connection,
                    train_cutoff: date = date(2014, 12, 31),
                    test_cutoff: date = date(2021, 12, 31),
                    crash_start: int = 2015,
                    crash_end: int = 2021) -> list[dict]:
    """Measure post-test_cutoff field churn split by crash vs. no-crash in [crash_start, crash_end].

    Denominator: public, at-grade crossings open as of `test_cutoff` that received at least one
    post-`test_cutoff` revision (so unrevised stale records do not masquerade as unchanged).
    Also computes pre-2015 vs. post-2015 null rates on the public, at-grade open population.
    """
    have = {r[0] for r in conn.execute("SELECT DISTINCT as_of_date FROM mart.crossing_snapshots")}
    need = {train_cutoff, test_cutoff, CURRENT_SENTINEL}
    if not need.issubset(have):
        raise NotReady(f"crossing snapshots missing cutoffs {sorted(need - have)}; run build-crossing-snapshots")

    conn.commit()  # end read-only implicit transaction so with conn.transaction() is top-level
    results: list[dict] = []
    with conn.transaction():
        conn.execute("TRUNCATE mart.crossing_churn_audit")
        for field_name, expr, bucket in AUDIT_FIELDS:
            # For non-closure fields, compare only where both as-of and current values are non-null
            # so newly populated Form 71 fields do not masquerade as physical changes.
            if field_name == "is_open":
                comparable = "TRUE"
                changed = "a.is_open IS DISTINCT FROM b.is_open"
            else:
                comparable = f"a.{field_name} IS NOT NULL AND b.{field_name} IS NOT NULL"
                changed = f"({expr.format(t='a')}) IS DISTINCT FROM ({expr.format(t='b')})"

            row = conn.execute(
                f"""
                WITH post_revised AS (
                    SELECT DISTINCT crossing_id FROM (
                        SELECT crossing_id FROM clean.fra_crossing_history WHERE revision_date > %(test_cutoff)s
                        UNION
                        SELECT crossing_id FROM clean.fra_crossing_inventory WHERE revision_date > %(test_cutoff)s
                    ) u
                ),
                crashed AS (
                    SELECT DISTINCT crossing_id
                    FROM clean.fra_crossing_incidents
                    WHERE crossing_id IS NOT NULL
                      AND extract(year FROM incident_date)::int BETWEEN %(crash_start)s AND %(crash_end)s
                ),
                paired AS (
                    SELECT
                        a.crossing_id,
                        (c.crossing_id IS NOT NULL) AS had_crash,
                        ({comparable}) AS is_comp,
                        ({changed}) AS did_change
                    FROM mart.crossing_snapshots a
                    JOIN post_revised r ON r.crossing_id = a.crossing_id
                    JOIN mart.crossing_snapshots b
                      ON b.crossing_id = a.crossing_id AND b.as_of_date = %(cur_cutoff)s
                    LEFT JOIN crashed c ON c.crossing_id = a.crossing_id
                    WHERE a.as_of_date = %(test_cutoff)s
                      AND a.is_open
                      AND a.crossing_type = 'Public'
                      AND a.crossing_position = 'At Grade'
                ),
                nulls AS (
                    SELECT
                        avg((({field_name}) IS NULL)::int) FILTER (WHERE as_of_date = %(train_cutoff)s) AS null_pre,
                        avg((({field_name}) IS NULL)::int) FILTER (WHERE as_of_date = %(test_cutoff)s)  AS null_post
                    FROM mart.crossing_snapshots
                    WHERE as_of_date IN (%(train_cutoff)s, %(test_cutoff)s)
                      AND is_open
                      AND crossing_type = 'Public'
                      AND crossing_position = 'At Grade'
                )
                SELECT
                    count(*) FILTER (WHERE NOT had_crash AND is_comp)::int                AS n_rev_no,
                    count(*) FILTER (WHERE NOT had_crash AND is_comp AND did_change)::int AS n_chg_no,
                    count(*) FILTER (WHERE had_crash AND is_comp)::int                    AS n_rev_yes,
                    count(*) FILTER (WHERE had_crash AND is_comp AND did_change)::int     AS n_chg_yes,
                    (SELECT null_pre FROM nulls)::double precision                        AS null_pre,
                    (SELECT null_post FROM nulls)::double precision                       AS null_post
                FROM paired
                """,
                {
                    "train_cutoff": train_cutoff,
                    "test_cutoff": test_cutoff,
                    "cur_cutoff": CURRENT_SENTINEL,
                    "crash_start": crash_start,
                    "crash_end": crash_end,
                },
            ).fetchone()

            n_rev_no, n_chg_no, n_rev_yes, n_chg_yes, null_pre, null_post = row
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
