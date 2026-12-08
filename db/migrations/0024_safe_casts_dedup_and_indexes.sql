-- Phase B migration:
--   1. Replace exception-handling PL/pgSQL try_numeric / try_date / try_int with PostgreSQL 16+/18
--      LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE functions using pg_input_is_valid (~17x faster,
--      rejects NaN/Infinity, and makes try_date strictly timezone-invariant for ISO timestamps).
--   2. Deduplicate clean.fra_crossing_inventory (by crossing_id) and clean.fra_crossing_incidents
--      (by reportkey) so downstream joins in mart.crossing_counts and
--      mart.fra_fatal_crossing_incidents are structurally 1:1.
--   3. Derive mart.fra_fatal_crossing_incidents from clean.fra_crossing_incidents using safe
--      try_int (avoiding 525 MB raw scans and unguarded ::int casts).
--   4. Fix clean.fars_crashes YEAR cast and clean.nws_forecast boolean/array guards.
--   5. Expose maint_railroad_code & subdivision on clean.fra_accidents and add covering/partial
--      indexes for analytics, linkage, and Quarto site queries.

-- NOTE: pg_input_is_valid() is STABLE/PARALLEL SAFE; using LANGUAGE plpgsql without an EXCEPTION
-- block avoids both PL/pgSQL subtransaction overhead and SQL-inliner constant-folding of untaken
-- CAST branches, while remaining PARALLEL SAFE for multi-worker matview refreshes (~10-17x faster).
CREATE OR REPLACE FUNCTION public.try_numeric(t text) RETURNS numeric
LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE AS $$
DECLARE
    s text := btrim(t);
    n numeric;
BEGIN
    IF NOT pg_input_is_valid(s, 'numeric') THEN
        RETURN NULL;
    END IF;
    n := s::numeric;
    IF n IN ('NaN'::numeric, 'Infinity'::numeric, '-Infinity'::numeric) THEN
        RETURN NULL;
    END IF;
    RETURN n;
END $$;

CREATE OR REPLACE FUNCTION public.try_date(t text) RETURNS date
LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE AS $$
DECLARE
    s text := btrim(t);
    d date;
BEGIN
    IF s = '' OR lower(s) IN ('now', 'today', 'yesterday', 'tomorrow', 'infinity', '-infinity', 'epoch') THEN
        RETURN NULL;
    END IF;
    IF s ~ '^\d{4}-\d{2}-\d{2}($|[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$)' THEN
        IF pg_input_is_valid(left(s, 10), 'date') THEN
            d := left(s, 10)::date;
            IF isfinite(d) THEN
                RETURN d;
            END IF;
        END IF;
        RETURN NULL;
    END IF;
    IF pg_input_is_valid(s, 'date') THEN
        d := s::date;
        IF isfinite(d) THEN
            RETURN d;
        END IF;
        RETURN NULL;
    END IF;
    IF pg_input_is_valid(s, 'timestamp') THEN
        d := (s::timestamp)::date;
        IF isfinite(d) THEN
            RETURN d;
        END IF;
        RETURN NULL;
    END IF;
    IF pg_input_is_valid(s, 'timestamptz') THEN
        d := (s::timestamptz AT TIME ZONE 'UTC')::date;
        IF isfinite(d) THEN
            RETURN d;
        END IF;
        RETURN NULL;
    END IF;
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION public.try_int(t text) RETURNS int
LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE AS $$
DECLARE
    s text := btrim(t);
    n numeric;
BEGIN
    IF NOT pg_input_is_valid(s, 'numeric') THEN
        RETURN NULL;
    END IF;
    n := s::numeric;
    IF n IN ('NaN'::numeric, 'Infinity'::numeric, '-Infinity'::numeric) THEN
        RETURN NULL;
    END IF;
    IF trunc(n) = n AND n BETWEEN -2147483648 AND 2147483647 THEN
        RETURN n::int;
    END IF;
    RETURN NULL;
END $$;

-- Drop dependent materialized views in reverse dependency order before recreating.
DROP MATERIALIZED VIEW IF EXISTS mart.fra_fatal_crossing_incidents;
DROP MATERIALIZED VIEW IF EXISTS mart.crossing_counts;
DROP MATERIALIZED VIEW IF EXISTS clean.fra_crossing_inventory;
DROP MATERIALIZED VIEW IF EXISTS clean.fra_crossing_incidents;
DROP MATERIALIZED VIEW IF EXISTS clean.fra_accidents;
DROP MATERIALIZED VIEW IF EXISTS clean.fars_crashes;
DROP MATERIALIZED VIEW IF EXISTS clean.nws_forecast;

-- 1. clean.fra_crossing_inventory: 1 row per crossing_id (latest substantive revision wins).
CREATE MATERIALIZED VIEW clean.fra_crossing_inventory AS
SELECT DISTINCT ON (crossing_id)
    crossing_id, is_open, railroad_code, state, county_name, latitude, longitude,
    day_thru_trains, night_thru_trains, switching_trains, movements_per_day,
    aadt, aadt_year, signs_or_signals, gate_configuration,
    revision_date, is_sentinel_date, report_status, reason_code, reason_description,
    report_type, reporting_agency_type, crossing_closed, crossing_type, crossing_position,
    trains_per_year, wd_code, install_date_active_wa, whistle_ban, illuminated,
    channel_median, max_timetable_speed, main_tracks, crossing_angle, traffic_lanes,
    highway_near, highway_speed_limit, development_type, highway_paved
FROM (
    SELECT
        payload->>'crossingid'                                          AS crossing_id,
        (payload->>'crossingclosed') IS DISTINCT FROM 'Yes'             AS is_open,
        payload->>'railroadcode'                                        AS railroad_code,
        payload->>'statename'                                           AS state,
        payload->>'countyname'                                          AS county_name,
        public.try_numeric(payload->>'latitude')::double precision      AS latitude,
        public.try_numeric(payload->>'longitude')::double precision     AS longitude,
        public.try_numeric(payload->>'totaldaylightthrutrains')         AS day_thru_trains,
        public.try_numeric(payload->>'totalnighttimethrutrains')        AS night_thru_trains,
        public.try_numeric(payload->>'totalswitchingtrains')            AS switching_trains,
        public.try_numeric(payload->>'movementsperday')                 AS movements_per_day,
        public.try_numeric(payload->>'annualaveragedailytrafficcount')  AS aadt,
        NULLIF(public.try_int(payload->>'annualaveragedailytrafficyear'), 1970) AS aadt_year,
        payload->>'signsorsignals'                                      AS signs_or_signals,
        payload->>'gateconfiguration'                                   AS gate_configuration,
        NULLIF(d.rev_dt, DATE '1970-01-01')                             AS revision_date,
        (d.rev_dt = DATE '1970-01-01')                                  AS is_sentinel_date,
        payload->>'reportstatus'                                        AS report_status,
        payload->>'reasoncode'                                          AS reason_code,
        payload->>'reasondescription'                                   AS reason_description,
        payload->>'reporttype'                                          AS report_type,
        payload->>'reportingagencytype'                                 AS reporting_agency_type,
        payload->>'crossingclosed'                                      AS crossing_closed,
        payload->>'crossingtype'                                        AS crossing_type,
        payload->>'crossingposition'                                    AS crossing_position,
        public.try_int(payload->>'trainsperyear')                       AS trains_per_year,
        payload->>'wdcode'                                              AS wd_code,
        NULLIF(NULLIF(btrim(payload->>'installationdateactivewa'), ''), '-1') AS install_date_active_wa,
        payload->>'whistleban'                                          AS whistle_ban,
        payload->>'crossingilluminated'                                 AS illuminated,
        payload->>'channeldevicemedian'                                 AS channel_median,
        public.try_numeric(payload->>'maximumtimetablespeed')           AS max_timetable_speed,
        public.try_int(payload->>'numberofmaintracks')                  AS main_tracks,
        payload->>'smallestcrossingangle'                               AS crossing_angle,
        public.try_int(payload->>'trafficlane')                         AS traffic_lanes,
        payload->>'highwaynear'                                         AS highway_near,
        public.try_numeric(payload->>'highwayspeedlimit')               AS highway_speed_limit,
        payload->>'developmenttype'                                     AS development_type,
        payload->>'highwaypaved'                                        AS highway_paved,
        payload::text                                                   AS raw_key
    FROM raw.fra_crossing_inventory
    CROSS JOIN LATERAL (SELECT public.try_date(payload->>'revisiondate') AS rev_dt) d
    WHERE payload->>'crossingid' IS NOT NULL
) s
ORDER BY crossing_id,
         revision_date DESC NULLS LAST,
         (reason_code IN ('15','14','16','19','23')) DESC NULLS LAST,
         is_open ASC,
         raw_key;

CREATE UNIQUE INDEX fra_xing_inv_pk ON clean.fra_crossing_inventory (crossing_id);
CREATE INDEX fra_xing_inv_id_rev_idx
    ON clean.fra_crossing_inventory (crossing_id, revision_date DESC NULLS LAST)
    INCLUDE (state, county_name);
CREATE INDEX fra_xing_inv_rev_idx
    ON clean.fra_crossing_inventory (revision_date)
    WHERE revision_date IS NOT NULL;

-- 2. clean.fra_crossing_incidents: 1 row per reportkey, exposing incident_time & city for linkage.
CREATE MATERIALIZED VIEW clean.fra_crossing_incidents AS
SELECT DISTINCT ON (COALESCE(reportkey, md5(raw_key)))
    reportkey, crossing_id, incident_date, state_code, county_code,
    highway_user, train_speed_mph, users_killed, users_injured,
    incident_time, city
FROM (
    SELECT
        payload->>'reportkey'                             AS reportkey,
        payload::text                                     AS raw_key,
        payload->>'gradecrossingid'                       AS crossing_id,
        public.try_date(payload->>'date')                 AS incident_date,
        payload->>'statecode'                             AS state_code,
        payload->>'countycode'                            AS county_code,
        payload->>'highwayuser'                           AS highway_user,
        public.try_numeric(payload->>'trainspeed')        AS train_speed_mph,
        public.try_int(payload->>'crossinguserskilled')   AS users_killed,
        public.try_int(payload->>'crossingusersinjured')  AS users_injured,
        CASE WHEN payload->>'time' ~ '^(0?[0-9]|1[0-2]):[0-5][0-9] [AP]M$'
             THEN make_time(
                    (split_part(payload->>'time', ':', 1)::int % 12)
                      + CASE WHEN payload->>'time' LIKE '%PM' THEN 12 ELSE 0 END,
                    substr(split_part(payload->>'time', ':', 2), 1, 2)::int, 0)
        END                                               AS incident_time,
        payload->>'cityname'                              AS city
    FROM raw.fra_crossing_incidents
) s
ORDER BY COALESCE(reportkey, md5(raw_key)),
         incident_date DESC NULLS LAST,
         users_killed DESC NULLS LAST,
         users_injured DESC NULLS LAST,
         raw_key;

CREATE UNIQUE INDEX fra_xing_inc_reportkey_uidx
    ON clean.fra_crossing_incidents (reportkey)
    WHERE reportkey IS NOT NULL;
CREATE INDEX fra_xing_inc_id_idx3   ON clean.fra_crossing_incidents (crossing_id);
CREATE INDEX fra_xing_inc_date_idx3 ON clean.fra_crossing_incidents (incident_date);
CREATE INDEX fra_xing_inc_date_cid_idx
    ON clean.fra_crossing_incidents (incident_date, crossing_id)
    WHERE crossing_id IS NOT NULL;

-- 3. mart.crossing_counts & mart.fra_fatal_crossing_incidents (derived cleanly from clean.*).
CREATE MATERIALIZED VIEW mart.crossing_counts AS
WITH yearly AS (
    SELECT crossing_id, extract(year FROM incident_date)::int AS yr, count(*)::int AS n
    FROM clean.fra_crossing_incidents
    WHERE crossing_id IS NOT NULL
    GROUP BY 1, 2
)
SELECT i.crossing_id, i.state, i.railroad_code, i.latitude, i.longitude,
       (COALESCE(i.day_thru_trains,0) + COALESCE(i.night_thru_trains,0) + COALESCE(i.switching_trains,0))::double precision AS trains_per_day,
       i.aadt::double precision AS aadt, i.signs_or_signals, i.gate_configuration,
       y.yr, COALESCE(y.n, 0)::int AS incidents
FROM clean.fra_crossing_inventory i
LEFT JOIN yearly y USING (crossing_id)
WHERE i.is_open AND i.latitude IS NOT NULL AND i.longitude IS NOT NULL;

CREATE INDEX crossing_counts_id_idx6 ON mart.crossing_counts (crossing_id);

CREATE MATERIALIZED VIEW mart.fra_fatal_crossing_incidents AS
SELECT
    r.reportkey,
    r.crossing_id,
    r.incident_date,
    r.incident_time,
    r.users_killed,
    r.state_code AS state_fips,
    r.city,
    i.latitude,
    i.longitude
FROM clean.fra_crossing_incidents r
JOIN clean.fra_crossing_inventory i ON i.crossing_id = r.crossing_id
WHERE COALESCE(r.users_killed, 0) > 0
  AND i.latitude IS NOT NULL AND i.longitude IS NOT NULL
  AND r.incident_date IS NOT NULL;

CREATE INDEX fra_fatal_date_lat_lon_idx
    ON mart.fra_fatal_crossing_incidents (incident_date, latitude, longitude);

-- 4. clean.fra_accidents: preserve all 25 existing columns + expose maint_railroad_code & subdivision.
CREATE MATERIALIZED VIEW clean.fra_accidents AS
SELECT
    payload->>'reportkey'                                  AS reportkey,
    payload->>'incidentkey'                                AS incidentkey,
    public.try_date(payload->>'date')                      AS accident_date,
    public.try_int(payload->>'year')                       AS year,
    payload->>'reportingrailroadcode'                      AS railroad_code,
    payload->>'reportingrailroadname'                      AS railroad_name,
    payload->>'stateabbr'                                  AS state,
    payload->>'countycode'                                 AS county_code,
    payload->>'countyname'                                 AS county_name,
    public.try_numeric(payload->>'latitude')::double precision  AS latitude,
    public.try_numeric(payload->>'longitude')::double precision AS longitude,
    payload->>'accidenttype'                               AS accident_type,
    payload->>'accident_type_code'                         AS accident_type_code,
    payload->>'primaryaccidentcausecode'                   AS primary_cause_code,
    payload->>'primaryaccidentcause'                       AS primary_cause,
    payload->>'weathercondition'                           AS weather,
    public.try_numeric(payload->>'temperature')            AS temperature_f,
    public.try_numeric(payload->>'trainspeed')             AS train_speed_mph,
    public.try_numeric(payload->>'totaldamagecost')        AS total_damage_usd,
    public.try_int(payload->>'hazmatcars')                 AS hazmat_cars,
    public.try_int(payload->>'hazmatcarsdamaged')          AS hazmat_cars_damaged,
    public.try_int(payload->>'hazmatreleasedcars')         AS hazmat_cars_released,
    public.try_int(payload->>'totalkilledform54')          AS killed,
    public.try_int(payload->>'totalinjuredform54')         AS injured,
    payload->>'gxid'                                       AS crossing_id,
    NULLIF(payload->>'maintenancerailroadcode', '')        AS maint_railroad_code,
    NULLIF(btrim(payload->>'subdivision'), '')             AS subdivision
FROM raw.fra_accidents;

CREATE INDEX fra_accidents_date_idx3  ON clean.fra_accidents (accident_date);
CREATE INDEX fra_accidents_state_idx3 ON clean.fra_accidents (state, county_code);
CREATE INDEX fra_accidents_yr_key_idx
    ON clean.fra_accidents (year, reportkey)
    INCLUDE (temperature_f, primary_cause_code)
    WHERE year >= 2012;

-- 5. clean.fars_crashes: use try_int(YEAR) consistently in crash_date + partial rail index.
CREATE MATERIALIZED VIEW clean.fars_crashes AS
SELECT * FROM (
    SELECT
        public.try_int(payload->>'YEAR')            AS year,
        public.try_int(payload->>'ST_CASE')         AS st_case,
        CASE WHEN public.try_int(payload->>'YEAR') IS NOT NULL
              AND public.try_int(payload->>'MONTH') BETWEEN 1 AND 12
              AND public.try_int(payload->>'DAY') BETWEEN 1 AND 31
             THEN public.try_date(format(
                    '%s-%s-%s',
                    public.try_int(payload->>'YEAR'),
                    public.try_int(payload->>'MONTH'),
                    public.try_int(payload->>'DAY')
                  ))
        END                                         AS crash_date,
        CASE WHEN public.try_int(payload->>'HOUR') BETWEEN 0 AND 24
             THEN public.try_int(payload->>'HOUR') END AS hour,
        CASE WHEN public.try_int(payload->>'MINUTE') BETWEEN 0 AND 59
             THEN public.try_int(payload->>'MINUTE') END AS minute,
        lpad(payload->>'STATE', 2, '0')             AS state_fips,
        payload->>'STATENAME'                       AS state_name,
        payload->>'CITYNAME'                        AS city,
        CASE WHEN public.try_numeric(payload->>'LATITUDE') BETWEEN 17 AND 72
             THEN public.try_numeric(payload->>'LATITUDE')::double precision END AS latitude,
        CASE WHEN public.try_numeric(payload->>'LONGITUD') BETWEEN -180 AND -60
             THEN public.try_numeric(payload->>'LONGITUD')::double precision END AS longitude,
        public.try_int(payload->>'FATALS')          AS fatals,
        NULLIF(NULLIF(payload->>'RAIL', '0000000'), '9999999') AS rail_crossing_id,
        (payload->>'RELJCT2NAME') = 'Railway Grade Crossing'   AS flagged_rail_crossing
    FROM raw.fars_crashes
) c
WHERE year IS NOT NULL AND crash_date IS NOT NULL;

CREATE INDEX fars_date_idx4 ON clean.fars_crashes (crash_date);
CREATE INDEX fars_rail_id_idx
    ON clean.fars_crashes (year, rail_crossing_id, crash_date)
    WHERE rail_crossing_id IS NOT NULL;

-- 6. clean.nws_forecast: guard non-array periods and safe boolean parsing.
CREATE MATERIALIZED VIEW clean.nws_forecast AS
SELECT public.try_int(r.payload->>'cell_lat')  AS cell_lat,
       public.try_int(r.payload->>'cell_lon')  AS cell_lon,
       r.payload->>'generated'                 AS generated,
       public.try_date(p->>'start')            AS day,
       CASE lower(p->>'day')
           WHEN 'true'  THEN TRUE
           WHEN 'false' THEN FALSE
       END                                     AS daytime,
       public.try_numeric(p->>'temp_f')        AS temp_f,
       r.fetched_at
FROM raw.nws_forecast r
CROSS JOIN LATERAL jsonb_array_elements(
    CASE WHEN jsonb_typeof(r.payload->'periods') = 'array'
         THEN r.payload->'periods'
         ELSE '[]'::jsonb
    END
) p;

CREATE INDEX nws_forecast_cell_idx ON clean.nws_forecast (cell_lat, cell_lon, day);

-- 7. Covering indexes on remaining large clean.* materialized views.
CREATE INDEX IF NOT EXISTS stb_ep724_measure_cover_idx
    ON clean.stb_ep724 (measure, sub_measure, railroad_mark, period_start)
    INCLUDE (value);

CREATE INDEX IF NOT EXISTS narn_lines_owner_subdiv_idx
    ON clean.narn_lines (owner, subdivision)
    INCLUDE (miles, state)
    WHERE subdivision IS NOT NULL;

-- Refresh FEMA view so UTC midnight timestamps reflect timezone-invariant try_date().
REFRESH MATERIALIZED VIEW clean.fema_declarations;
