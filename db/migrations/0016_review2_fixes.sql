-- Review round 2.
-- (a) try_int must not round: '0.6' is junk, not 1. Only integral values convert.
CREATE OR REPLACE FUNCTION public.try_int(t text) RETURNS int
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE n numeric;
BEGIN
    n := NULLIF(btrim(t), '')::numeric;
    IF n = trunc(n) THEN RETURN n::int; END IF;
    RETURN NULL;
EXCEPTION WHEN others THEN
    RETURN NULL;
END $$;

-- (b) FARS: crashes with an unknown/unparseable date cannot be linked or analysed by date, so the
-- view drops them again (0015 had accidentally kept them with a NULL crash_date).
DROP MATERIALIZED VIEW IF EXISTS clean.fars_crashes;
CREATE MATERIALIZED VIEW clean.fars_crashes AS
SELECT * FROM (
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
) c
WHERE year IS NOT NULL AND crash_date IS NOT NULL;
CREATE INDEX fars_date_idx3 ON clean.fars_crashes (crash_date);

-- (c) refresh the views whose values depend on try_int
REFRESH MATERIALIZED VIEW clean.fra_accidents;
REFRESH MATERIALIZED VIEW clean.fra_crossing_incidents;
REFRESH MATERIALIZED VIEW clean.fema_declarations;
