-- A role that can read every table and change none: what the MCP server
-- (`python -m app.mcp`) runs as.
--
-- WHY A ROLE AND NOT A PROMISE. The server only ever sends fixed queries, so
-- it does not write by construction — but "by construction" is a property of
-- today's code. A role without INSERT, UPDATE, DELETE or TRUNCATE makes "the
-- assistant cannot change your data" a fact the database enforces, whatever a
-- later edit of the server does by mistake.
--
-- NOLOGIN, on purpose. The server connects with the same DATABASE_URL as the
-- app and drops to this role with SET ROLE as its first statement, so there is
-- no second password to choose, store or forget to change, and nothing about
-- the database is published that was not before.
--
-- FUTURE TABLES TOO. ALTER DEFAULT PRIVILEGES makes every table that a later
-- migration creates readable by the role as well, so a new view of the data
-- does not need a grant that somebody has to remember.
--
-- A DATABASE THAT WILL NOT LET US CREATE ROLES STILL STARTS. On a managed
-- Postgres the app's user often lacks CREATEROLE. Failing here would stop the
-- dashboard from starting over a feature it does not use, so the step is
-- skipped with a notice instead; the MCP server then refuses to answer and
-- points to the statements an administrator can run, in UPGRADING.md.
--
-- THREE STEPS, EACH ON ITS OWN. Creating the role, joining it and granting
-- it the tables can each be refused separately — an administrator may have
-- created the role already for a user who may not grant it to itself — and one
-- refusal must not undo the others: the app's user owns the tables and can
-- always grant SELECT on them. A step that is skipped is NOT retried later
-- (the ledger records this migration as applied either way); UPGRADING.md has
-- the statements to finish it by hand.
--
-- Additive: a new role and grants, nothing existing touched. Rolling back the
-- code leaves the role in place and unused.
DO $$
BEGIN
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gammagrid_reader') THEN
            CREATE ROLE gammagrid_reader NOLOGIN;
        END IF;
    EXCEPTION WHEN insufficient_privilege THEN
        RAISE NOTICE 'gammagrid_reader not created (%) — see UPGRADING.md', SQLERRM;
    END;

    -- Needed even by the role's creator: on Postgres 16 creating a role gives
    -- its creator ADMIN on it but not the right to SET ROLE to it.
    BEGIN
        EXECUTE format('GRANT gammagrid_reader TO %I', current_user);
    EXCEPTION WHEN insufficient_privilege OR undefined_object THEN
        RAISE NOTICE 'gammagrid_reader not granted to %: % — see UPGRADING.md', current_user, SQLERRM;
    END;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gammagrid_reader') THEN
        BEGIN
            GRANT USAGE ON SCHEMA public TO gammagrid_reader;
            GRANT SELECT ON ALL TABLES IN SCHEMA public TO gammagrid_reader;
            ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO gammagrid_reader;
        EXCEPTION WHEN insufficient_privilege THEN
            RAISE NOTICE 'gammagrid_reader not granted the tables (%) — see UPGRADING.md', SQLERRM;
        END;
    END IF;
END
$$;
