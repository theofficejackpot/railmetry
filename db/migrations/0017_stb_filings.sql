-- STB EP 724 weekly filings: one spreadsheet per railroad per week, i.e. the figures as filed,
-- unlike the consolidated portal dataset, which holds today's values.
-- Loaded incrementally (a published filing is fetched once), so rows are keyed by URL.
CREATE TABLE IF NOT EXISTS raw.stb_filings (
    url          text PRIMARY KEY,
    railroad     text NOT NULL,               -- folder name on stb.gov (BNSF, CN, CSX, NS, UP)
    filing_date  date NOT NULL,               -- date in the file name
    fetched_at   timestamptz NOT NULL DEFAULT now(),
    sha256       text NOT NULL,
    payload      jsonb NOT NULL               -- {"rows": [[cell,...]], "parsed": {...}|null, "error": text|null}
);

CREATE MATERIALIZED VIEW IF NOT EXISTS clean.stb_filings AS
SELECT
    CASE railroad WHEN 'CSX' THEN 'CSXT' ELSE railroad END AS railroad_mark,  -- match the portal's marks
    public.try_date(payload#>>'{parsed,week_began}')       AS week_began,
    public.try_date(payload#>>'{parsed,week_ended}')       AS week_ended,
    filing_date,
    public.try_numeric(payload#>>'{parsed,speed}')         AS system_speed_mph,
    public.try_numeric(payload#>>'{parsed,dwell}')         AS system_dwell_hours,
    url
FROM raw.stb_filings
WHERE public.try_date(payload#>>'{parsed,week_began}') IS NOT NULL;
CREATE INDEX IF NOT EXISTS stb_filings_week_idx ON clean.stb_filings (railroad_mark, week_began);
