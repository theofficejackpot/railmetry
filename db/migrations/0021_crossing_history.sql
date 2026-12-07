-- Historical Form 71 crossing inventory revisions (vhwz-raag, Expired) and expanded columns
-- on the current inventory (m2f8-22s6, Current) for field-churn auditing and point-in-time
-- as-of crossing snapshots.
--
-- seq preserves upstream Socrata :id order as a deterministic same-day tie-breaker.
CREATE TABLE IF NOT EXISTS raw.fra_crossing_history (
    seq     bigserial PRIMARY KEY,
    payload jsonb NOT NULL
);

CREATE MATERIALIZED VIEW IF NOT EXISTS clean.fra_crossing_history AS
SELECT
    seq,
    payload->>'crossingid'                                          AS crossing_id,
    NULLIF(try_date(payload->>'revisiondate'), DATE '1970-01-01')   AS revision_date,
    (try_date(payload->>'revisiondate') = DATE '1970-01-01')        AS is_sentinel_date,
    payload->>'reportstatus'                                        AS report_status,
    payload->>'reasoncode'                                          AS reason_code,
    payload->>'reasondescription'                                   AS reason_description,
    payload->>'reporttype'                                          AS report_type,
    payload->>'reportingagencytype'                                 AS reporting_agency_type,
    (payload->>'crossingclosed') IS DISTINCT FROM 'Yes'             AS is_open,
    payload->>'crossingclosed'                                      AS crossing_closed,
    payload->>'crossingtype'                                        AS crossing_type,
    payload->>'crossingposition'                                    AS crossing_position,
    payload->>'railroadcode'                                        AS railroad_code,
    payload->>'statename'                                           AS state,
    payload->>'countyname'                                          AS county_name,
    try_numeric(payload->>'latitude')::double precision             AS latitude,
    try_numeric(payload->>'longitude')::double precision            AS longitude,
    try_numeric(payload->>'totaldaylightthrutrains')                AS day_thru_trains,
    try_numeric(payload->>'totalnighttimethrutrains')               AS night_thru_trains,
    try_numeric(payload->>'totalswitchingtrains')                   AS switching_trains,
    try_numeric(payload->>'movementsperday')                        AS movements_per_day,
    try_int(payload->>'trainsperyear')                              AS trains_per_year,
    try_numeric(payload->>'annualaveragedailytrafficcount')         AS aadt,
    NULLIF(try_int(payload->>'annualaveragedailytrafficyear'), 1970) AS aadt_year,
    payload->>'wdcode'                                              AS wd_code,
    payload->>'signsorsignals'                                      AS signs_or_signals,
    payload->>'gateconfiguration'                                   AS gate_configuration,
    NULLIF(NULLIF(btrim(payload->>'installationdateactivewa'), ''), '-1') AS install_date_active_wa,
    payload->>'whistleban'                                          AS whistle_ban,
    payload->>'crossingilluminated'                                 AS illuminated,
    payload->>'channeldevicemedian'                                 AS channel_median,
    try_numeric(payload->>'maximumtimetablespeed')                  AS max_timetable_speed,
    try_int(payload->>'numberofmaintracks')                         AS main_tracks,
    payload->>'smallestcrossingangle'                               AS crossing_angle,
    try_int(payload->>'trafficlane')                                AS traffic_lanes,
    payload->>'highwaynear'                                         AS highway_near,
    try_numeric(payload->>'highwayspeedlimit')                      AS highway_speed_limit,
    payload->>'developmenttype'                                     AS development_type,
    payload->>'highwaypaved'                                        AS highway_paved
FROM raw.fra_crossing_history;

CREATE INDEX IF NOT EXISTS fra_xing_hist_id_rev_idx
    ON clean.fra_crossing_history (crossing_id, revision_date DESC NULLS LAST, seq DESC);
CREATE INDEX IF NOT EXISTS fra_xing_hist_rev_idx
    ON clean.fra_crossing_history (revision_date);

-- Expand clean.fra_crossing_inventory to expose the matching Form 71 fields while keeping
-- every existing column name and type identical for downstream views and tests.
DROP MATERIALIZED VIEW IF EXISTS mart.fra_fatal_crossing_incidents;
DROP MATERIALIZED VIEW IF EXISTS mart.crossing_counts;
DROP MATERIALIZED VIEW IF EXISTS clean.fra_crossing_inventory;

CREATE MATERIALIZED VIEW clean.fra_crossing_inventory AS
SELECT
    payload->>'crossingid'                                          AS crossing_id,
    (payload->>'crossingclosed') IS DISTINCT FROM 'Yes'             AS is_open,
    payload->>'railroadcode'                                        AS railroad_code,
    payload->>'statename'                                           AS state,
    payload->>'countyname'                                          AS county_name,
    try_numeric(payload->>'latitude')::double precision             AS latitude,
    try_numeric(payload->>'longitude')::double precision            AS longitude,
    try_numeric(payload->>'totaldaylightthrutrains')                AS day_thru_trains,
    try_numeric(payload->>'totalnighttimethrutrains')               AS night_thru_trains,
    try_numeric(payload->>'totalswitchingtrains')                   AS switching_trains,
    try_numeric(payload->>'movementsperday')                        AS movements_per_day,
    try_numeric(payload->>'annualaveragedailytrafficcount')         AS aadt,
    NULLIF(try_int(payload->>'annualaveragedailytrafficyear'), 1970) AS aadt_year,
    payload->>'signsorsignals'                                      AS signs_or_signals,
    payload->>'gateconfiguration'                                   AS gate_configuration,
    NULLIF(try_date(payload->>'revisiondate'), DATE '1970-01-01')   AS revision_date,
    (try_date(payload->>'revisiondate') = DATE '1970-01-01')        AS is_sentinel_date,
    payload->>'reportstatus'                                        AS report_status,
    payload->>'reasoncode'                                          AS reason_code,
    payload->>'reasondescription'                                   AS reason_description,
    payload->>'reporttype'                                          AS report_type,
    payload->>'reportingagencytype'                                 AS reporting_agency_type,
    payload->>'crossingclosed'                                      AS crossing_closed,
    payload->>'crossingtype'                                        AS crossing_type,
    payload->>'crossingposition'                                    AS crossing_position,
    try_int(payload->>'trainsperyear')                              AS trains_per_year,
    payload->>'wdcode'                                              AS wd_code,
    NULLIF(NULLIF(btrim(payload->>'installationdateactivewa'), ''), '-1') AS install_date_active_wa,
    payload->>'whistleban'                                          AS whistle_ban,
    payload->>'crossingilluminated'                                 AS illuminated,
    payload->>'channeldevicemedian'                                 AS channel_median,
    try_numeric(payload->>'maximumtimetablespeed')                  AS max_timetable_speed,
    try_int(payload->>'numberofmaintracks')                         AS main_tracks,
    payload->>'smallestcrossingangle'                               AS crossing_angle,
    try_int(payload->>'trafficlane')                                AS traffic_lanes,
    payload->>'highwaynear'                                         AS highway_near,
    try_numeric(payload->>'highwayspeedlimit')                      AS highway_speed_limit,
    payload->>'developmenttype'                                     AS development_type,
    payload->>'highwaypaved'                                        AS highway_paved
FROM raw.fra_crossing_inventory;

CREATE INDEX fra_xing_inv_id_idx3 ON clean.fra_crossing_inventory (crossing_id);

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
CREATE INDEX crossing_counts_id_idx5 ON mart.crossing_counts (crossing_id);

CREATE MATERIALIZED VIEW mart.fra_fatal_crossing_incidents AS
SELECT
    r.payload->>'reportkey'                          AS reportkey,
    r.payload->>'gradecrossingid'                    AS crossing_id,
    public.try_date(r.payload->>'date')              AS incident_date,
    CASE WHEN r.payload->>'time' ~ '^(0?[0-9]|1[0-2]):[0-5][0-9] [AP]M$'
         THEN make_time(
                (split_part(r.payload->>'time', ':', 1)::int % 12)
                  + CASE WHEN r.payload->>'time' LIKE '%PM' THEN 12 ELSE 0 END,
                substr(split_part(r.payload->>'time', ':', 2), 1, 2)::int, 0)
    END                                              AS incident_time,
    public.try_numeric(r.payload->>'crossinguserskilled')::int AS users_killed,
    r.payload->>'statecode'                          AS state_fips,
    r.payload->>'cityname'                           AS city,
    i.latitude, i.longitude
FROM raw.fra_crossing_incidents r
JOIN clean.fra_crossing_inventory i ON i.crossing_id = r.payload->>'gradecrossingid'
WHERE COALESCE(public.try_numeric(r.payload->>'crossinguserskilled'), 0) > 0
  AND i.latitude IS NOT NULL AND i.longitude IS NOT NULL
  AND public.try_date(r.payload->>'date') IS NOT NULL;
CREATE INDEX fra_fatal_date_idx2 ON mart.fra_fatal_crossing_incidents (incident_date);
