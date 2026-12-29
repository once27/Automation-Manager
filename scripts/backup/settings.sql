-- What an operator can switch off or limit, one line each. Run it in the old and in the
-- restored database (psql -At -f settings.sql) and compare: a restore undoes changes
-- made after the backup. Retention and revoked secrets are not here: see go_live.sql,
-- which also takes over disabled people, removed access rules and persistent sessions
-- that were revoked, expired or reset.
\set ON_ERROR_STOP on
SELECT concat_ws(' ', 'tenant', id, slug, 'status=' || status,
                 'capture_traces=' || capture_traces,
                 'max_concurrent_jobs=' || coalesce(max_concurrent_jobs::text, 'none'))
FROM tenants
UNION ALL
SELECT concat_ws(' ', 'pool', id, name, 'max_concurrency=' || max_concurrency, 'labels=' || labels::text)
FROM worker_pools
UNION ALL
SELECT concat_ws(' ', 'worker', id, name, 'disabled=' || (status = 'DISABLED'),
                 'pool=' || coalesce(pool_id::text, 'none'), 'region=' || coalesce(region, 'none'))
FROM workers
UNION ALL
SELECT concat_ws(' ', 'workflow', id, name, 'enabled=' || enabled) FROM workflow_families
UNION ALL
SELECT concat_ws(' ', 'workflow version', id, name, version, 'enabled=' || enabled,
                 'retry_safe=' || retry_safe, 'result_access=' || coalesce(result_access, 'not_stated'),
                 'checksum=' || checksum)
FROM workflows
UNION ALL
-- By ID only: which group or person it is stays out of a printed comparison.
SELECT concat_ws(' ', 'access rule', id, 'kind=' || kind, 'role=' || role,
                 'read_traces=' || read_traces)
FROM access_rules
UNION ALL
SELECT concat_ws(' ', 'user', id, 'status=' || status) FROM users
ORDER BY 1;
