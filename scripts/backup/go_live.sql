-- Put a restored database into service, only once it is safe to start an API on it.
--
--     psql -w -d postgres -v live=browserfleet -f go_live.sql
--
-- LOCAL_DEVELOPMENT.md, "Back up and restore PostgreSQL", has the whole procedure. It
-- needs <live>_restored (the restored backup, at the current schema) and
-- <live>_before_restore (the database it replaces, renamed), and nothing may be
-- connected to either. It takes over from the old one what a restore undoes and what
-- cannot wait: revoked and expired secrets, how long screenshots are kept, because the
-- API's clean-up deletes the objects for good, and who may log in: a disabled person
-- stays disabled, an access rule that was removed is removed, and every session ends. A
-- workflow version whose results were restricted is restricted again; a mark is only ever
-- added. A persistent session that was revoked, expired or reset since the backup stays
-- so, and the data keys of its saved states are destroyed. It then checks that, and as
-- its last step renames <live>_restored to <live>.
-- Until then no service finds its database.
--
-- Without the old database, add -v old_is_lost=yes: every secret is revoked, every access
-- rule removed and every screenshot kept until an operator decides again, and every
-- persistent session is revoked, for good: make new ones. Which results were restricted
-- since the backup cannot be known: restrict them before an API starts.
--
-- It stops at the first error with an exit code other than 0, and can be run again.
\set ON_ERROR_STOP on
\pset footer off
\set old :live _before_restore
\set restored :live _restored

\if :{?old_is_lost}

\c :restored
BEGIN;
UPDATE api_keys SET revoked_at = now() WHERE revoked_at IS NULL;
UPDATE worker_credentials SET revoked_at = now() WHERE revoked_at IS NULL;
UPDATE artifacts SET retention_until = NULL WHERE retention_until IS NOT NULL;
UPDATE tenants SET artifact_retention_days = 0; -- 0: forever
-- Nobody knows any more who was disabled or which rule was removed since the backup.
DELETE FROM user_sessions;
DELETE FROM access_rules;
-- Nor which persistent session was revoked. A lease held for an upload would never end
-- once its snapshot is discarded; those of unfinished runs are ended by the scheduler.
UPDATE session_leases AS held
SET status = 'released', outcome = 'superseded', released_at = now()
WHERE held.status = 'active' AND EXISTS (
    SELECT FROM session_snapshots AS upload
    WHERE upload.tenant_id = held.tenant_id AND upload.session_id = held.session_id
      AND upload.attempt_id = held.attempt_id AND upload.status = 'declared');
UPDATE session_snapshots SET status = 'discarded', wrapped_key = NULL;
UPDATE browser_sessions
SET status = 'revoked', revoked_at = now(), generation = generation + 1,
    storage_ref = NULL, storage_version = NULL
WHERE status <> 'revoked';
COMMIT;

\else

-- Fails here when there is nothing to put into service, such as on a second run after
-- success: before any list is written, because an error later would leave the lists behind.
\c :restored
\c :old
SET default_transaction_read_only = on;
-- Through files: a list of IDs can be too long for a command line. In a directory of
-- this run, or two runs at once would read each other's lists; \copy takes no variable.
\set lists `mktemp -d /tmp/bf_go_live.XXXXXX`
\cd :lists
\copy (SELECT id, revoked_at, expires_at FROM api_keys) TO 'api_keys'
\copy (SELECT id, revoked_at, expires_at FROM worker_credentials) TO 'worker_credentials'
\copy (SELECT id, artifact_retention_days FROM tenants) TO 'tenants'
\copy (SELECT id, retention_until FROM artifacts) TO 'artifacts'
-- A release before login has neither rules nor a provider's ID for a person.
SELECT to_regclass('access_rules') IS NOT NULL AS has_login \gset
\if :has_login
\copy (SELECT id, tenant_id, created_at, oidc_issuer, oidc_subject, role, status FROM users WHERE status <> 'active') TO 'barred_people'
\copy (SELECT id FROM access_rules) TO 'access_rules'
\else
\copy (SELECT id, tenant_id, created_at, NULL, NULL, role, status FROM users WHERE status <> 'active') TO 'barred_people'
\copy (SELECT id FROM users WHERE false) TO 'access_rules'
\endif
-- A release before the mark has no restricted version.
SELECT EXISTS (SELECT FROM pg_attribute WHERE attrelid = 'workflows'::regclass
    AND attname = 'result_access' AND NOT attisdropped) AS has_marks \gset
\if :has_marks
\copy (SELECT id, result_access IS NOT DISTINCT FROM 'restricted' AS restricted, workflow_family_id FROM workflows) TO 'workflows'
\else
\copy (SELECT id, false, workflow_family_id FROM workflows) TO 'workflows'
\endif
-- A release before persistent sessions has no generation, and nothing was ever reset.
SELECT EXISTS (SELECT FROM pg_attribute WHERE attrelid = 'browser_sessions'::regclass
    AND attname = 'generation' AND NOT attisdropped) AS has_sessions \gset
\if :has_sessions
\copy (SELECT id, status, revoked_at, generation FROM browser_sessions) TO 'browser_sessions'
\else
\copy (SELECT id, status, NULL, 1 FROM browser_sessions) TO 'browser_sessions'
\endif

\c :restored
CREATE TEMP TABLE old_api_keys (id uuid PRIMARY KEY, revoked_at timestamptz, expires_at timestamptz);
CREATE TEMP TABLE old_worker_credentials (LIKE old_api_keys INCLUDING ALL);
CREATE TEMP TABLE old_tenants (id uuid PRIMARY KEY, artifact_retention_days integer);
CREATE TEMP TABLE old_artifacts (id uuid PRIMARY KEY, retention_until timestamptz);
CREATE TEMP TABLE old_barred_people (id uuid PRIMARY KEY, tenant_id uuid, created_at timestamptz,
    oidc_issuer text, oidc_subject text, role text, status text);
CREATE TEMP TABLE old_access_rules (id uuid PRIMARY KEY);
CREATE TEMP TABLE old_workflows (id uuid PRIMARY KEY, restricted boolean, workflow_family_id uuid);
CREATE TEMP TABLE old_browser_sessions (id uuid PRIMARY KEY, status text,
    revoked_at timestamptz, generation integer);
\copy old_api_keys FROM 'api_keys'
\copy old_worker_credentials FROM 'worker_credentials'
\copy old_tenants FROM 'tenants'
\copy old_artifacts FROM 'artifacts'
\copy old_barred_people FROM 'barred_people'
\copy old_access_rules FROM 'access_rules'
\copy old_workflows FROM 'workflows'
\copy old_browser_sessions FROM 'browser_sessions'
\cd /tmp
\set removed `rm -r :lists`

BEGIN;
-- least() ignores NULL: an expiry is only ever brought forward.
UPDATE api_keys AS new
SET revoked_at = coalesce(new.revoked_at, old.revoked_at),
    expires_at = least(new.expires_at, old.expires_at)
FROM old_api_keys AS old
WHERE old.id = new.id
  AND (new.revoked_at IS NULL AND old.revoked_at IS NOT NULL
       OR new.expires_at IS DISTINCT FROM least(new.expires_at, old.expires_at));
UPDATE worker_credentials AS new
SET revoked_at = coalesce(new.revoked_at, old.revoked_at),
    expires_at = least(new.expires_at, old.expires_at)
FROM old_worker_credentials AS old
WHERE old.id = new.id
  AND (new.revoked_at IS NULL AND old.revoked_at IS NOT NULL
       OR new.expires_at IS DISTINCT FROM least(new.expires_at, old.expires_at));
-- A secret the old database does not know is one that it refuses.
UPDATE api_keys SET revoked_at = now()
WHERE revoked_at IS NULL AND id NOT IN (SELECT id FROM old_api_keys);
UPDATE worker_credentials SET revoked_at = now()
WHERE revoked_at IS NULL AND id NOT IN (SELECT id FROM old_worker_credentials);
UPDATE tenants AS new SET artifact_retention_days = old.artifact_retention_days
FROM old_tenants AS old
WHERE old.id = new.id
  AND new.artifact_retention_days IS DISTINCT FROM old.artifact_retention_days;
-- An artifact that only the restored database has keeps its expiry: the clean-up had
-- deleted its object, and then its row in the old one.
UPDATE artifacts AS new SET retention_until = old.retention_until
FROM old_artifacts AS old
WHERE old.id = new.id AND new.retention_until IS DISTINCT FROM old.retention_until;
-- No session of the backup goes on: it may have been ended since, and nobody can tell.
DELETE FROM user_sessions;
-- A rule keeps its ID and its content for life, so another ID is another rule.
DELETE FROM access_rules WHERE id NOT IN (SELECT id FROM old_access_rules);
UPDATE users AS new SET status = old.status
FROM old_barred_people AS old
WHERE old.id = new.id AND new.status IS DISTINCT FROM old.status;
-- Somebody who first logged in after the backup has no row in it. Without one, a rule for
-- their group would let them in again as a new person. The email address, which is only
-- shown, is not taken over.
INSERT INTO users (id, tenant_id, created_at, oidc_issuer, oidc_subject, role, status)
SELECT id, tenant_id, created_at, oidc_issuer, oidc_subject, role, status
FROM old_barred_people
WHERE oidc_subject IS NOT NULL
  AND id NOT IN (SELECT id FROM users)
  AND tenant_id IN (SELECT id FROM tenants)
ON CONFLICT ON CONSTRAINT uq_users_tenant_oidc_identity DO UPDATE SET status = excluded.status;
-- Whose results are restricted. A version that only the restored database has is
-- restricted too, whatever it says, if the old one restricts any version of its workflow:
-- nobody can tell what was decided about it, and an operator can open it again.
CREATE TEMP VIEW to_restrict AS
SELECT new.id FROM workflows AS new LEFT JOIN old_workflows AS old USING (id)
WHERE new.result_access IS DISTINCT FROM 'restricted'
  AND (old.restricted
       OR old.id IS NULL AND new.workflow_family_id IN
          (SELECT workflow_family_id FROM old_workflows WHERE restricted));
UPDATE workflows SET result_access = 'restricted' WHERE id IN (SELECT id FROM to_restrict);
-- A persistent session is a saved login. One that the old database revoked, expired or
-- reset comes back with its data keys, and so does its state. A revocation and a reset
-- raise the generation, and what was saved under an earlier one is thrown away.
UPDATE browser_sessions AS new
SET generation = old.generation, storage_ref = NULL, storage_version = NULL,
    restore_failed_at = NULL
FROM old_browser_sessions AS old
WHERE old.id = new.id AND old.generation > new.generation;
UPDATE browser_sessions AS new
SET status = 'revoked', revoked_at = old.revoked_at
FROM old_browser_sessions AS old
WHERE old.id = new.id AND old.status = 'revoked' AND new.status <> 'revoked';
UPDATE browser_sessions AS new SET status = 'expired'
FROM old_browser_sessions AS old
WHERE old.id = new.id AND old.status = 'expired' AND new.status = 'available';
-- As for a secret: a session the old database does not know is one that it refuses.
UPDATE browser_sessions
SET status = 'revoked', revoked_at = now(), generation = generation + 1,
    storage_ref = NULL, storage_version = NULL
WHERE status <> 'revoked' AND id NOT IN (SELECT id FROM old_browser_sessions);
CREATE TEMP VIEW unusable_states AS
SELECT state.id, state.tenant_id, state.session_id, state.attempt_id, state.status
FROM session_snapshots AS state
JOIN browser_sessions AS kept
  ON kept.tenant_id = state.tenant_id AND kept.id = state.session_id
WHERE kept.status <> 'available' OR kept.generation <> state.generation;
-- Before the states are discarded: a lease held for one of these uploads would never end.
UPDATE session_leases AS held
SET status = 'released', outcome = 'superseded', released_at = now()
WHERE held.status = 'active' AND EXISTS (
    SELECT FROM unusable_states AS upload
    WHERE upload.tenant_id = held.tenant_id AND upload.session_id = held.session_id
      AND upload.attempt_id = held.attempt_id AND upload.status = 'declared');
UPDATE session_snapshots SET status = 'discarded', wrapped_key = NULL
WHERE id IN (SELECT id FROM unusable_states);

-- Whatever way the values got here, or did not. Keep this check when the statements
-- above are replaced by commands.
DO $check$
DECLARE
    strangers bigint;
    accepted bigint;
    kept_otherwise bigint;
    sessions bigint;
    rules bigint;
    people bigint;
    open_results bigint;
    open_sessions bigint;
BEGIN
    -- Tenants are never deleted, so another or an empty database is noticed here.
    SELECT count(*) INTO strangers FROM tenants
    WHERE id NOT IN (SELECT id FROM old_tenants);
    IF strangers > 0 THEN
        RAISE EXCEPTION 'not put into service: the old database lacks % tenant(s) of the backup; is it the right one?',
            strangers;
    END IF;
    SELECT count(*) INTO accepted FROM (
        SELECT old.id AS old_id, new.revoked_at, new.expires_at, old.revoked_at AS old_revoked_at,
               old.expires_at AS old_expires_at
        FROM api_keys AS new LEFT JOIN old_api_keys AS old USING (id)
        UNION ALL
        SELECT old.id, new.revoked_at, new.expires_at, old.revoked_at, old.expires_at
        FROM worker_credentials AS new LEFT JOIN old_worker_credentials AS old USING (id)
    ) AS secret
    WHERE revoked_at IS NULL
      AND (old_id IS NULL OR old_revoked_at IS NOT NULL
           OR coalesce(expires_at, 'infinity') > coalesce(old_expires_at, 'infinity'));
    SELECT (SELECT count(*) FROM tenants AS new JOIN old_tenants AS old USING (id)
            WHERE new.artifact_retention_days IS DISTINCT FROM old.artifact_retention_days)
         + (SELECT count(*) FROM artifacts AS new JOIN old_artifacts AS old USING (id)
            WHERE new.retention_until IS DISTINCT FROM old.retention_until)
    INTO kept_otherwise;
    IF accepted > 0 OR kept_otherwise > 0 THEN
        RAISE EXCEPTION 'not put into service: % secret(s) would be accepted that the old database refuses, % retention(s) differ',
            accepted, kept_otherwise;
    END IF;
    SELECT count(*) INTO sessions FROM user_sessions;
    SELECT count(*) INTO rules FROM access_rules
    WHERE id NOT IN (SELECT id FROM old_access_rules);
    SELECT count(*) INTO people FROM old_barred_people AS old
    WHERE old.tenant_id IN (SELECT id FROM tenants)
      AND (old.oidc_subject IS NOT NULL OR old.id IN (SELECT id FROM users))
      AND NOT EXISTS (
        SELECT FROM users AS new
        WHERE new.status = old.status
          AND (new.id = old.id
               OR (new.tenant_id, new.oidc_issuer, new.oidc_subject)
                  = (old.tenant_id, old.oidc_issuer, old.oidc_subject)));
    IF sessions > 0 OR rules > 0 OR people > 0 THEN
        RAISE EXCEPTION 'not put into service: % session(s) and % access rule(s) are left that the old database refuses, % disabled person(s) could log in',
            sessions, rules, people;
    END IF;
    SELECT count(*) INTO open_results FROM to_restrict;
    IF open_results > 0 THEN
        RAISE EXCEPTION 'not put into service: the results of % workflow version(s) would be open that the old database restricts',
            open_results;
    END IF;
    SELECT (SELECT count(*) FROM browser_sessions AS new
            LEFT JOIN old_browser_sessions AS old USING (id)
            WHERE old.id IS NULL AND new.status <> 'revoked'
               OR old.status = 'revoked' AND new.status <> 'revoked'
               OR old.status = 'expired' AND new.status = 'available'
               OR old.generation > new.generation)
         + (SELECT count(*) FROM session_snapshots AS state
            JOIN browser_sessions AS kept
              ON kept.tenant_id = state.tenant_id AND kept.id = state.session_id
            WHERE state.wrapped_key IS NOT NULL
              AND (kept.status <> 'available' OR kept.generation <> state.generation))
    INTO open_sessions;
    IF open_sessions > 0 THEN
        RAISE EXCEPTION 'not put into service: % persistent session(s) or saved state(s) would be usable that the old database ended or reset',
            open_sessions;
    END IF;
END
$check$;
COMMIT;

SELECT (SELECT count(*) FROM old_api_keys WHERE revoked_at IS NOT NULL) AS keys_revoked_in_old,
       (SELECT count(*) FROM old_worker_credentials WHERE revoked_at IS NOT NULL) AS credentials_revoked_in_old,
       (SELECT count(*) FROM artifacts JOIN old_artifacts USING (id)) AS artifacts_in_both,
       (SELECT count(*) FROM old_barred_people) AS people_disabled_in_old,
       (SELECT count(*) FROM access_rules) AS access_rules_kept,
       (SELECT count(*) FROM workflows WHERE result_access = 'restricted') AS versions_restricted,
       (SELECT count(*) FROM old_browser_sessions WHERE status <> 'available') AS sessions_ended_in_old;

\endif

\c postgres
ALTER DATABASE :"restored" RENAME TO :"live";
\echo IN SERVICE: :live
