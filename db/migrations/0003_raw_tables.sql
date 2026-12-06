-- raw.*: one row per upstream record, stored verbatim as JSONB so ingestion never breaks on
-- schema drift. Typing happens in clean.* materialized views.
CREATE TABLE IF NOT EXISTS raw.fra_accidents          (payload jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS raw.fra_crossing_incidents (payload jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS raw.fra_crossing_inventory (payload jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS raw.stb_ep724              (payload jsonb NOT NULL);
