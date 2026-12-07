-- BTS North American Rail Network (US lines) and the nearest-line assignment of FRA accidents.
CREATE TABLE IF NOT EXISTS raw.narn_lines (
    payload    jsonb NOT NULL,           -- {id, owner, division, subdiv, state, miles, coords:[[lon,lat],...]}
    fetched_at timestamptz NOT NULL DEFAULT now()
);

CREATE MATERIALIZED VIEW IF NOT EXISTS clean.narn_lines AS
SELECT public.try_int(payload->>'id')     AS line_id,
       payload->>'owner'                  AS owner,
       NULLIF(payload->>'division','')    AS division,
       NULLIF(payload->>'subdiv','')      AS subdivision,
       payload->>'state'                  AS state,
       public.try_numeric(payload->>'miles') AS miles
FROM raw.narn_lines;

-- Filled by `railkit match-track` (also run by `refresh`).
CREATE TABLE IF NOT EXISTS mart.accident_track (
    reportkey        text PRIMARY KEY,
    line_id          int NOT NULL,
    owner            text,
    division         text,
    subdivision      text,
    dist_m           double precision NOT NULL,
    owner_matched    boolean NOT NULL,   -- the line's owner is the railroad that maintains the track
    reported_subdivision text            -- what the accident report itself says, for validation
);
