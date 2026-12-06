-- Review fix: only the crossing-inventory view tolerated junk in numeric-looking text columns
-- (0009). One prose value anywhere else aborted a whole refresh. Recreate every remaining clean
-- view with safe casts. Behaviour for valid data is unchanged.
CREATE OR REPLACE FUNCTION public.try_int(t text) RETURNS int
LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN
    RETURN NULLIF(btrim(t), '')::numeric::int;
EXCEPTION WHEN others THEN
    RETURN NULL;
END $$;

DROP MATERIALIZED VIEW IF EXISTS mart.crossing_counts;
DROP MATERIALIZED VIEW IF EXISTS clean.fra_crossing_incidents;
DROP MATERIALIZED VIEW IF EXISTS clean.fra_accidents;
DROP MATERIALIZED VIEW IF EXISTS clean.stb_ep724;
DROP MATERIALIZED VIEW IF EXISTS clean.fema_declarations;
DROP MATERIALIZED VIEW IF EXISTS clean.fars_crashes;

CREATE MATERIALIZED VIEW clean.fra_accidents AS
SELECT
    payload->>'reportkey'                           AS reportkey,
    payload->>'incidentkey'                         AS incidentkey,
    try_date(payload->>'date')                      AS accident_date,
    try_int(payload->>'year')                       AS year,
    payload->>'reportingrailroadcode'               AS railroad_code,
    payload->>'reportingrailroadname'               AS railroad_name,
    payload->>'stateabbr'                           AS state,
    payload->>'countycode'                          AS county_code,
    payload->>'countyname'                          AS county_name,
    try_numeric(payload->>'latitude')::double precision  AS latitude,
    try_numeric(payload->>'longitude')::double precision AS longitude,
    payload->>'accidenttype'                        AS accident_type,
    payload->>'accident_type_code'                  AS accident_type_code,
    payload->>'primaryaccidentcausecode'            AS primary_cause_code,
    payload->>'primaryaccidentcause'                AS primary_cause,
    payload->>'weathercondition'                    AS weather,
    try_numeric(payload->>'temperature')            AS temperature_f,
    try_numeric(payload->>'trainspeed')             AS train_speed_mph,
    try_numeric(payload->>'totaldamagecost')        AS total_damage_usd,
    try_int(payload->>'hazmatcars')                 AS hazmat_cars,
    try_int(payload->>'hazmatcarsdamaged')          AS hazmat_cars_damaged,
    try_int(payload->>'hazmatreleasedcars')         AS hazmat_cars_released,
    try_int(payload->>'totalkilledform54')          AS killed,
    try_int(payload->>'totalinjuredform54')         AS injured,
    payload->>'gxid'                                AS crossing_id
FROM raw.fra_accidents;
CREATE INDEX fra_accidents_date_idx2  ON clean.fra_accidents (accident_date);
CREATE INDEX fra_accidents_state_idx2 ON clean.fra_accidents (state, county_code);

-- The STB portal exposes no amendment flag or submission timestamp, so duplicate keys cannot be
-- ordered by recency. None exist as of 2026-12-06; if one appears, the loader logs a warning and
-- this view keeps a deterministic row (longest period, then highest value) rather than failing.
CREATE MATERIALIZED VIEW clean.stb_ep724 AS
SELECT DISTINCT ON (railroad_mark, measure, sub_measure, period_start)
    railroad_mark, railroad_name, measure, measure_full, sub_measure,
    period_start, period_end, value, units, element_num
FROM (
    SELECT
        payload->>'railroad_mark'                          AS railroad_mark,
        payload->>'railroad_name'                          AS railroad_name,
        payload->>'measure_name_analytics'                 AS measure,
        payload->>'measure_name_full'                      AS measure_full,
        COALESCE(payload->>'sub_measure_analytics','')     AS sub_measure,
        try_date(payload->>'report_period_start_date_analytics') AS period_start,
        try_date(payload->>'report_period_end_date_analytics')   AS period_end,
        try_numeric(payload->>'fact_value_analytics')::double precision AS value,
        payload->>'measure_units'                          AS units,
        try_int(payload->>'data_element_num')              AS element_num
    FROM raw.stb_ep724
) s
WHERE period_start IS NOT NULL
ORDER BY railroad_mark, measure, sub_measure, period_start, period_end DESC NULLS LAST, value DESC NULLS LAST;
CREATE UNIQUE INDEX stb_ep724_pk2 ON clean.stb_ep724 (railroad_mark, measure, sub_measure, period_start);

CREATE MATERIALIZED VIEW clean.fra_crossing_incidents AS
SELECT
    payload->>'reportkey'                       AS reportkey,
    payload->>'gradecrossingid'                 AS crossing_id,
    try_date(payload->>'date')                  AS incident_date,
    payload->>'statecode'                       AS state_code,
    payload->>'countycode'                      AS county_code,
    payload->>'highwayuser'                     AS highway_user,
    try_numeric(payload->>'trainspeed')         AS train_speed_mph,
    try_int(payload->>'crossinguserskilled')    AS users_killed,
    try_int(payload->>'crossingusersinjured')   AS users_injured
FROM raw.fra_crossing_incidents;
CREATE INDEX fra_xing_inc_id_idx2   ON clean.fra_crossing_incidents (crossing_id);
CREATE INDEX fra_xing_inc_date_idx2 ON clean.fra_crossing_incidents (incident_date);

CREATE MATERIALIZED VIEW clean.fema_declarations AS
SELECT
    try_int(payload->>'disasterNumber')         AS disaster_number,
    payload->>'declarationType'                 AS declaration_type,
    payload->>'incidentType'                    AS incident_type,
    payload->>'declarationTitle'                AS title,
    payload->>'state'                           AS state,
    payload->>'fipsStateCode'                   AS state_fips,
    payload->>'fipsCountyCode'                  AS county_fips,
    (payload->>'fipsStateCode') || (payload->>'fipsCountyCode') AS fips5,
    try_date(payload->>'declarationDate')       AS declared_date,
    try_date(payload->>'incidentBeginDate')     AS begin_date,
    COALESCE(try_date(payload->>'incidentEndDate'), try_date(payload->>'incidentBeginDate')) AS end_date
FROM raw.fema_declarations;
CREATE INDEX fema_dates_idx2 ON clean.fema_declarations (state, begin_date, end_date);

CREATE MATERIALIZED VIEW clean.fars_crashes AS
SELECT
    try_int(payload->>'YEAR')                   AS year,
    try_int(payload->>'ST_CASE')                AS st_case,
    CASE WHEN try_int(payload->>'MONTH') BETWEEN 1 AND 12 AND try_int(payload->>'DAY') BETWEEN 1 AND 31
         THEN try_date(format('%s-%s-%s', payload->>'YEAR', try_int(payload->>'MONTH'), try_int(payload->>'DAY')))
    END                                         AS crash_date,
    NULLIF(try_int(payload->>'HOUR'), 99)       AS hour,
    NULLIF(try_int(payload->>'MINUTE'), 99)     AS minute,
    lpad(payload->>'STATE', 2, '0')             AS state_fips,
    payload->>'STATENAME'                       AS state_name,
    payload->>'CITYNAME'                        AS city,
    CASE WHEN try_numeric(payload->>'LATITUDE')  BETWEEN 17 AND 72     THEN try_numeric(payload->>'LATITUDE')::double precision  END AS latitude,
    CASE WHEN try_numeric(payload->>'LONGITUD')  BETWEEN -180 AND -60  THEN try_numeric(payload->>'LONGITUD')::double precision  END AS longitude,
    try_int(payload->>'FATALS')                 AS fatals,
    NULLIF(NULLIF(payload->>'RAIL','0000000'),'9999999') AS rail_crossing_id,
    (payload->>'RELJCT2NAME') = 'Railway Grade Crossing' AS flagged_rail_crossing
FROM raw.fars_crashes
WHERE try_int(payload->>'YEAR') IS NOT NULL;
CREATE INDEX fars_date_idx2 ON clean.fars_crashes (crash_date);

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
CREATE INDEX crossing_counts_id_idx4 ON mart.crossing_counts (crossing_id);
