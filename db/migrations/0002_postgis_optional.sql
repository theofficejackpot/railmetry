-- PostGIS is required from Phase 3 (crossing map). Phase 1 tables store plain lat/lon,
-- so this migration must not fail on machines without PostGIS installed yet.
DO $$
BEGIN
    CREATE EXTENSION IF NOT EXISTS postgis;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE 'PostGIS not available (%); continuing without it', SQLERRM;
END $$;
