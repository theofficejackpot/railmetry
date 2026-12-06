-- Form 54 rail equipment accidents. Socrata omits nulls, so every field is read via ->>.
-- Lat/lon exist for only ~1/3 of rows; keep them nullable and join by state/county/date otherwise.
CREATE MATERIALIZED VIEW IF NOT EXISTS clean.fra_accidents AS
SELECT
    payload->>'reportkey'                          AS reportkey,
    payload->>'incidentkey'                        AS incidentkey,
    (payload->>'date')::timestamptz::date          AS accident_date,
    NULLIF(payload->>'year','')::int               AS year,
    payload->>'reportingrailroadcode'              AS railroad_code,
    payload->>'reportingrailroadname'              AS railroad_name,
    payload->>'stateabbr'                          AS state,
    payload->>'countycode'                         AS county_code,
    payload->>'countyname'                         AS county_name,
    NULLIF(payload->>'latitude','')::double precision  AS latitude,
    NULLIF(payload->>'longitude','')::double precision AS longitude,
    payload->>'accidenttype'                       AS accident_type,
    payload->>'accident_type_code'                 AS accident_type_code,
    payload->>'primaryaccidentcausecode'           AS primary_cause_code,
    payload->>'primaryaccidentcause'               AS primary_cause,
    payload->>'weathercondition'                   AS weather,
    NULLIF(payload->>'temperature','')::numeric    AS temperature_f,
    NULLIF(payload->>'trainspeed','')::numeric     AS train_speed_mph,
    NULLIF(payload->>'totaldamagecost','')::numeric AS total_damage_usd,
    NULLIF(payload->>'hazmatcars','')::int         AS hazmat_cars,
    NULLIF(payload->>'hazmatcarsdamaged','')::int  AS hazmat_cars_damaged,
    NULLIF(payload->>'hazmatreleasedcars','')::int AS hazmat_cars_released,
    NULLIF(payload->>'totalkilledform54','')::int  AS killed,
    NULLIF(payload->>'totalinjuredform54','')::int AS injured,
    payload->>'gxid'                               AS crossing_id
FROM raw.fra_accidents;
CREATE INDEX IF NOT EXISTS fra_accidents_date_idx  ON clean.fra_accidents (accident_date);
CREATE INDEX IF NOT EXISTS fra_accidents_state_idx ON clean.fra_accidents (state, county_code);
