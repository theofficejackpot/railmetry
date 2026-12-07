-- Expose fetched_at so that, if STB posts a replacement file for a week, the first one fetched
-- can be preferred deterministically.
DROP MATERIALIZED VIEW IF EXISTS clean.stb_filings;
CREATE MATERIALIZED VIEW clean.stb_filings AS
SELECT
    CASE railroad WHEN 'CSX' THEN 'CSXT' ELSE railroad END AS railroad_mark,
    public.try_date(payload#>>'{parsed,week_began}')       AS week_began,
    public.try_date(payload#>>'{parsed,week_ended}')       AS week_ended,
    filing_date,
    public.try_numeric(payload#>>'{parsed,speed}')         AS system_speed_mph,
    public.try_numeric(payload#>>'{parsed,dwell}')         AS system_dwell_hours,
    url,
    fetched_at
FROM raw.stb_filings
WHERE public.try_date(payload#>>'{parsed,week_began}') IS NOT NULL;
CREATE INDEX IF NOT EXISTS stb_filings_week_idx ON clean.stb_filings (railroad_mark, week_began);
