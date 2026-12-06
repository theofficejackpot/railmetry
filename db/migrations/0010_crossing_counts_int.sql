-- count(*) is bigint, which R reads as integer64 and silently mangles under arithmetic.
-- Counts per crossing-year are tiny; int is exact and portable.
DROP MATERIALIZED VIEW IF EXISTS mart.crossing_counts;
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
CREATE INDEX crossing_counts_id_idx3 ON mart.crossing_counts (crossing_id);
