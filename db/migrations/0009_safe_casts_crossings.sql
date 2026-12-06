-- Socrata "decoded" FRA tables sometimes hold prose in numeric-looking columns
-- (e.g. movementsperday = 'One or More  Movement Per Day'). A bad value must become NULL,
-- not abort a full load. Recreate the crossing views with safe casts.
CREATE OR REPLACE FUNCTION public.try_numeric(t text) RETURNS numeric
LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN
    RETURN NULLIF(btrim(t), '')::numeric;
EXCEPTION WHEN others THEN
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION public.try_date(t text) RETURNS date
LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN
    RETURN NULLIF(btrim(t), '')::timestamptz::date;
EXCEPTION WHEN others THEN
    RETURN NULL;
END $$;

DROP MATERIALIZED VIEW IF EXISTS mart.crossing_counts;
DROP MATERIALIZED VIEW IF EXISTS clean.fra_crossing_inventory;
CREATE MATERIALIZED VIEW clean.fra_crossing_inventory AS
SELECT
    payload->>'crossingid'                                   AS crossing_id,
    (payload->>'crossingclosed') IS DISTINCT FROM 'Yes'      AS is_open,
    payload->>'railroadcode'                                 AS railroad_code,
    payload->>'statename'                                    AS state,
    payload->>'countyname'                                   AS county_name,
    try_numeric(payload->>'latitude')::double precision      AS latitude,
    try_numeric(payload->>'longitude')::double precision     AS longitude,
    try_numeric(payload->>'totaldaylightthrutrains')         AS day_thru_trains,
    try_numeric(payload->>'totalnighttimethrutrains')        AS night_thru_trains,
    try_numeric(payload->>'totalswitchingtrains')            AS switching_trains,
    try_numeric(payload->>'movementsperday')                 AS movements_per_day,
    try_numeric(payload->>'annualaveragedailytrafficcount')  AS aadt,
    NULLIF(try_numeric(payload->>'annualaveragedailytrafficyear')::int, 1970) AS aadt_year,
    payload->>'signsorsignals'                               AS signs_or_signals,
    payload->>'gateconfiguration'                            AS gate_configuration,
    NULLIF(try_date(payload->>'revisiondate'), DATE '1970-01-01') AS revision_date
FROM raw.fra_crossing_inventory;
CREATE INDEX fra_xing_inv_id_idx2 ON clean.fra_crossing_inventory (crossing_id);

CREATE MATERIALIZED VIEW mart.crossing_counts AS
WITH yearly AS (
    SELECT crossing_id, extract(year FROM incident_date)::int AS yr, count(*) AS n
    FROM clean.fra_crossing_incidents
    WHERE crossing_id IS NOT NULL
    GROUP BY 1, 2
)
SELECT i.crossing_id, i.state, i.railroad_code, i.latitude, i.longitude,
       COALESCE(i.day_thru_trains,0) + COALESCE(i.night_thru_trains,0) + COALESCE(i.switching_trains,0) AS trains_per_day,
       i.aadt, i.signs_or_signals, i.gate_configuration,
       y.yr, COALESCE(y.n, 0) AS incidents
FROM clean.fra_crossing_inventory i
LEFT JOIN yearly y USING (crossing_id)
WHERE i.is_open AND i.latitude IS NOT NULL AND i.longitude IS NOT NULL;
CREATE INDEX crossing_counts_id_idx2 ON mart.crossing_counts (crossing_id);
