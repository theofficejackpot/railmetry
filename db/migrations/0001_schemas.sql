CREATE SCHEMA IF NOT EXISTS raw;
CREATE SCHEMA IF NOT EXISTS clean;
CREATE SCHEMA IF NOT EXISTS mart;

CREATE TABLE IF NOT EXISTS public.refresh_log (
    id          bigserial PRIMARY KEY,
    source      text        NOT NULL,
    status      text        NOT NULL,           -- loaded | skipped | failed
    source_version text,                        -- upstream "last updated" marker
    row_count   bigint,
    detail      text,
    fetched_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS refresh_log_source_idx ON public.refresh_log (source, id DESC);
