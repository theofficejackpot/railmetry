-- FRA Form 57 fatal crossing incidents with location (via the crossing inventory) and clock time.
-- Used by the FARS<->FRA linkage study. Location is the CROSSING's position, not the crash's.
CREATE MATERIALIZED VIEW IF NOT EXISTS mart.fra_fatal_crossing_incidents AS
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
CREATE INDEX IF NOT EXISTS fra_fatal_date_idx ON mart.fra_fatal_crossing_incidents (incident_date);
