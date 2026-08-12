-- 005_readonly_role.sql
--
-- A read-only role for the API to connect as.
--
-- The API is the only thing that speaks SQL to this database, and it never
-- writes. Giving it the owner account would mean a bug or an injection in a
-- web-facing service could drop a hypertable holding months of capture.
--
-- Created NOLOGIN on purpose. A password here would live in git forever and be
-- identical on every deployment. The operator sets one out of band, once, per
-- deployment:
--
--   ALTER ROLE ogn_readonly WITH LOGIN PASSWORD 'choose-a-real-one';
--
-- Until that is done the role exists and holds its grants but cannot connect,
-- which is the safe default.

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ogn_readonly') THEN
        CREATE ROLE ogn_readonly NOLOGIN;
    END IF;
END
$$;

GRANT USAGE ON SCHEMA public TO ogn_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO ogn_readonly;

-- Covers tables added by later migrations, so a new table is not silently
-- invisible to the API until someone remembers to grant on it. Applies to
-- objects created by the role running migrations, which is the owner account.
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT ON TABLES TO ogn_readonly;

-- Hypertable chunks live in an internal schema. TimescaleDB propagates grants
-- from the hypertable to its chunks, including chunks created later, so no
-- explicit grant on _timescaledb_internal is needed - and adding one would give
-- broader access than intended.
