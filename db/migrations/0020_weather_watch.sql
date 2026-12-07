-- Per-subdivision shape and typical traffic (built by `railkit build-sections`, also by `refresh`).
CREATE TABLE IF NOT EXISTS mart.subdivision (
    owner          text NOT NULL,
    subdivision    text NOT NULL,
    miles          double precision NOT NULL,
    trains_per_day double precision,           -- median through trains at its road crossings; NULL if none
    crossings      int NOT NULL,
    lines          jsonb NOT NULL,             -- thinned [[[lon,lat],...],...] for drawing
    cells          jsonb NOT NULL,             -- [[cell_lat, cell_lon, lat, lon],...] 1-degree weather cells
    PRIMARY KEY (owner, subdivision)
);

-- National Weather Service forecast, one row per 1-degree cell.
CREATE TABLE IF NOT EXISTS raw.nws_forecast (
    payload    jsonb NOT NULL,                 -- {cell_lat, cell_lon, url, generated, periods:[{start,temp_f,day}]}
    fetched_at timestamptz NOT NULL DEFAULT now()
);

CREATE MATERIALIZED VIEW IF NOT EXISTS clean.nws_forecast AS
SELECT public.try_int(payload->>'cell_lat')   AS cell_lat,
       public.try_int(payload->>'cell_lon')   AS cell_lon,
       payload->>'generated'                  AS generated,
       public.try_date(p->>'start')           AS day,
       (p->>'day')::boolean                   AS daytime,
       public.try_numeric(p->>'temp_f')       AS temp_f,
       fetched_at
FROM raw.nws_forecast, jsonb_array_elements(payload->'periods') p;
