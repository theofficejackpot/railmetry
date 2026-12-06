-- Output of `railkit link-fars-fra`: one row per linked FARS crash. Regular table (rewritten by the
-- command), not a materialized view, because it is produced by Python, not SQL.
-- NOTE: named links_* (not a mart matview) so refresh_marts() never touches it.
CREATE TABLE IF NOT EXISTS mart.fars_fra_links (
    year int NOT NULL, st_case int NOT NULL, reportkey text NOT NULL,
    score double precision NOT NULL, dist_km double precision, id_confirmed boolean NOT NULL,
    PRIMARY KEY (year, st_case)
);
