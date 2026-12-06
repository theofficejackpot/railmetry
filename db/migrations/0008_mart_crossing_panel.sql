-- Crossing-level modeling table. One row per OPEN crossing with usable location and exposure.
-- Incident counts are split by calendar year so models can be trained on early years and judged
-- on held-out later years ("does it rank next year's risky crossings?").
-- CAVEAT (documented on the Methods page): inventory values are CURRENT, not as of each year.
CREATE MATERIALIZED VIEW IF NOT EXISTS mart.crossing_counts AS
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
CREATE INDEX IF NOT EXISTS crossing_counts_id_idx ON mart.crossing_counts (crossing_id);
