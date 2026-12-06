CREATE TABLE IF NOT EXISTS raw.fars_crashes (payload jsonb NOT NULL);
-- FARS uses 77.7777 / 88.8888 / 99.9999 (and similar for longitude) as "not reported/unknown".
CREATE MATERIALIZED VIEW IF NOT EXISTS clean.fars_crashes AS
SELECT
    (payload->>'YEAR')::int AS year,
    (payload->>'ST_CASE')::int AS st_case,
    make_date((payload->>'YEAR')::int, NULLIF((payload->>'MONTH')::int, 99), NULLIF((payload->>'DAY')::int, 99)) AS crash_date,
    NULLIF((payload->>'HOUR')::int, 99)   AS hour,
    NULLIF((payload->>'MINUTE')::int, 99) AS minute,
    lpad((payload->>'STATE'), 2, '0')     AS state_fips,        -- FARS state codes equal FIPS
    payload->>'STATENAME'                  AS state_name,
    payload->>'CITYNAME'                   AS city,
    CASE WHEN (payload->>'LATITUDE')::numeric BETWEEN 17 AND 72 THEN (payload->>'LATITUDE')::double precision END  AS latitude,
    CASE WHEN (payload->>'LONGITUD')::numeric BETWEEN -180 AND -60 THEN (payload->>'LONGITUD')::double precision END AS longitude,
    (payload->>'FATALS')::int              AS fatals,
    NULLIF(NULLIF(payload->>'RAIL','0000000'),'9999999') AS rail_crossing_id,   -- FRA crossing ID when coded
    (payload->>'RELJCT2NAME') = 'Railway Grade Crossing' AS flagged_rail_crossing
FROM raw.fars_crashes
WHERE NULLIF((payload->>'MONTH')::int, 99) IS NOT NULL AND NULLIF((payload->>'DAY')::int, 99) IS NOT NULL;
CREATE INDEX IF NOT EXISTS fars_date_idx ON clean.fars_crashes (crash_date);
