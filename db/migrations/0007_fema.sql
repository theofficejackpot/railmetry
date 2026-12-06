CREATE TABLE IF NOT EXISTS raw.fema_declarations (payload jsonb NOT NULL);
-- One row per county (or tribal area) per disaster; statewide rows have county FIPS 000.
CREATE MATERIALIZED VIEW IF NOT EXISTS clean.fema_declarations AS
SELECT
    NULLIF(payload->>'disasterNumber','')::int                AS disaster_number,
    payload->>'declarationType'                               AS declaration_type,
    payload->>'incidentType'                                  AS incident_type,
    payload->>'declarationTitle'                              AS title,
    payload->>'state'                                         AS state,
    payload->>'fipsStateCode'                                 AS state_fips,
    payload->>'fipsCountyCode'                                AS county_fips,
    (payload->>'fipsStateCode') || (payload->>'fipsCountyCode') AS fips5,
    (payload->>'declarationDate')::timestamptz::date          AS declared_date,
    (payload->>'incidentBeginDate')::timestamptz::date        AS begin_date,
    COALESCE((payload->>'incidentEndDate')::timestamptz::date,
             (payload->>'incidentBeginDate')::timestamptz::date) AS end_date
FROM raw.fema_declarations;
CREATE INDEX IF NOT EXISTS fema_dates_idx ON clean.fema_declarations (state, begin_date, end_date);
