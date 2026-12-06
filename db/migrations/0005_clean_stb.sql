-- STB EP 724 weekly service metrics (long format). Take the latest value per
-- (railroad, measure, sub-measure, week) in case amended rows exist upstream.
CREATE MATERIALIZED VIEW IF NOT EXISTS clean.stb_ep724 AS
SELECT DISTINCT ON (railroad_mark, measure, sub_measure, period_start)
    railroad_mark, railroad_name, measure, measure_full, sub_measure,
    period_start, period_end, value, units, element_num
FROM (
    SELECT
        payload->>'railroad_mark'                                  AS railroad_mark,
        payload->>'railroad_name'                                  AS railroad_name,
        payload->>'measure_name_analytics'                         AS measure,
        payload->>'measure_name_full'                              AS measure_full,
        COALESCE(payload->>'sub_measure_analytics','')             AS sub_measure,
        (payload->>'report_period_start_date_analytics')::date     AS period_start,
        (payload->>'report_period_end_date_analytics')::date       AS period_end,
        NULLIF(payload->>'fact_value_analytics','')::double precision AS value,
        payload->>'measure_units'                                  AS units,
        NULLIF(payload->>'data_element_num','')::int               AS element_num
    FROM raw.stb_ep724
) s
WHERE period_start IS NOT NULL
ORDER BY railroad_mark, measure, sub_measure, period_start, period_end DESC;
CREATE UNIQUE INDEX IF NOT EXISTS stb_ep724_pk
    ON clean.stb_ep724 (railroad_mark, measure, sub_measure, period_start);
