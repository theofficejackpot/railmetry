-- Form 71 inventory holds CURRENT values only (trains/day, AADT as of last revision),
-- so exposure at the time of an old incident is approximate. Closed crossings are kept
-- but flagged; models should filter on is_open.
CREATE MATERIALIZED VIEW IF NOT EXISTS clean.fra_crossing_inventory AS
SELECT
    payload->>'crossingid'                                   AS crossing_id,
    (payload->>'crossingclosed') IS DISTINCT FROM 'Yes'      AS is_open,
    payload->>'railroadcode'                                 AS railroad_code,
    payload->>'statename'                                    AS state,
    payload->>'countyname'                                   AS county_name,
    NULLIF(payload->>'latitude','')::double precision        AS latitude,
    NULLIF(payload->>'longitude','')::double precision       AS longitude,
    NULLIF(payload->>'totaldaylightthrutrains','')::numeric  AS day_thru_trains,
    NULLIF(payload->>'totalnighttimethrutrains','')::numeric AS night_thru_trains,
    NULLIF(payload->>'totalswitchingtrains','')::numeric     AS switching_trains,
    NULLIF(payload->>'movementsperday','')::numeric          AS movements_per_day,
    NULLIF(payload->>'annualaveragedailytrafficcount','')::numeric AS aadt,
    NULLIF(NULLIF(payload->>'annualaveragedailytrafficyear','')::int, 1970) AS aadt_year,
    payload->>'signsorsignals'                               AS signs_or_signals,
    payload->>'gateconfiguration'                            AS gate_configuration,
    NULLIF(NULLIF(payload->>'revisiondate','')::timestamptz::date, DATE '1970-01-01') AS revision_date
FROM raw.fra_crossing_inventory;
CREATE INDEX IF NOT EXISTS fra_xing_inv_id_idx ON clean.fra_crossing_inventory (crossing_id);

CREATE MATERIALIZED VIEW IF NOT EXISTS clean.fra_crossing_incidents AS
SELECT
    payload->>'reportkey'                           AS reportkey,
    payload->>'gradecrossingid'                     AS crossing_id,
    (payload->>'date')::timestamptz::date           AS incident_date,
    payload->>'statecode'                           AS state_code,
    payload->>'countycode'                          AS county_code,
    payload->>'highwayuser'                         AS highway_user,
    NULLIF(payload->>'trainspeed','')::numeric      AS train_speed_mph,
    NULLIF(payload->>'crossinguserskilled','')::int AS users_killed,
    NULLIF(payload->>'crossingusersinjured','')::int AS users_injured
FROM raw.fra_crossing_incidents;
CREATE INDEX IF NOT EXISTS fra_xing_inc_id_idx   ON clean.fra_crossing_incidents (crossing_id);
CREATE INDEX IF NOT EXISTS fra_xing_inc_date_idx ON clean.fra_crossing_incidents (incident_date);
