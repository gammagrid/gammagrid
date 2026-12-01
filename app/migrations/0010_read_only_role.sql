-- A role that can read every table and change none: what the MCP server
-- (`python -m app.mcp`) runs as.
--
-- WHY A ROLE AND NOT A PROMISE. The server only ever sends fixed queries, so
-- it does not write by construction — but "by construction" is a property of
-- today's code. A role without INSERT, UPDATE, DELETE or TRUNCATE means a
-- write that a later edit of the server sends by mistake is refused by the
-- database. It guards against mistakes in the server's code, not against a
-- process that sends SQL of its own: a session can leave a role it switched
-- to. The server never puts a value from its client into SQL text.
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
    EXCEPTION
        WHEN insufficient_privilege THEN
            RAISE NOTICE 'gammagrid_reader not created (%) — see UPGRADING.md', SQLERRM;
        -- The role belongs to the whole cluster, the migration lock to one
        -- database: two GammaGrid databases on one server starting together
        -- can both try to create it. The loser finds it made by the winner.
        WHEN duplicate_object OR unique_violation THEN
            NULL;
    END;

    -- Needed even by the role's creator: on Postgres 16 creating a role gives
    -- its creator ADMIN on it but not the right to SET ROLE to it. Skipped
    -- when the user is already a member (an administrator granted it), so as
    -- not to report a refusal that changes nothing.
    BEGIN
        IF NOT pg_has_role(current_user, 'gammagrid_reader', 'MEMBER') THEN
            EXECUTE format('GRANT gammagrid_reader TO %I', current_user);
        END IF;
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
