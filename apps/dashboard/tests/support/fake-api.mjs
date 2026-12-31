import { createHash } from "node:crypto";
import { createServer } from "node:http";
import { once } from "node:events";

export const API_KEY = "bf_testkey0123456789_SENTINEL_secret";
export const SECRET_INPUT = "SECRET-JOB-INPUT-VALUE";
export const SECRET_RESULT = "SECRET-JOB-RESULT-VALUE";

export const JOB_STATES = [
  "QUEUED",
  "DISPATCHED",
  "RUNNING",
  "CANCEL_REQUESTED",
  "RETRY_PENDING",
  "SUCCEEDED",
  "FAILED",
  "CANCELLED",
  "TIMED_OUT",
];

export const WORKER_STATUSES = ["REGISTERING", "ONLINE", "BUSY", "DRAINING", "OFFLINE", "DISABLED", "ERROR"];

export const JOB_ID = "11111111-1111-4111-8111-111111111111";
export const WORKER_ID = "22222222-2222-4222-8222-222222222222";
export const WORKFLOW_ID = "33333333-3333-4333-8333-333333333333";
export const POOL_ID = "77777777-7777-4777-8777-777777777777";
export const MISSING_ID = "99999999-9999-4999-8999-999999999999";

/** A timestamp resolved when the fake API answers, so "10 seconds ago" is exact whenever the page is fetched. */
export function secondsAgo(seconds) {
  return `__ago:${seconds}`;
}

function resolveTime(value) {
  if (typeof value === "string" && value.startsWith("__ago:")) {
    return new Date(Date.now() - Number(value.slice(6)) * 1000).toISOString();
  }
  return value;
}

export function job(overrides = {}) {
  return {
    id: JOB_ID,
    workflow_family_id: "33333333-3333-4333-8333-333333333333",
    workflow_name: "example.page_title",
    workflow_version_id: "44444444-4444-4444-8444-444444444444",
    workflow_version: "1.0.0",
    status: "RUNNING",
    attempt_count: 1,
    max_attempts: 3,
    created_at: "2026-12-15T10:00:00Z",
    updated_at: "2026-12-15T10:00:05Z",
    version: 4,
    links: { self: `/api/v1/jobs/${JOB_ID}`, events: `/api/v1/jobs/${JOB_ID}/events` },
    ...overrides,
  };
}

export function jobDetail(overrides = {}) {
  return {
    ...job(),
    execution: { note: "EXECUTION-HIDDEN" },
    requirements: { note: "REQUIREMENTS-HIDDEN" },
    input: { url: SECRET_INPUT },
    retry_policy: { max_attempts: 3 },
    artifacts: {},
    result: { title: SECRET_RESULT },
    result_withheld: false,
    result_access: null,
    ...overrides,
  };
}

export function worker(overrides = {}) {
  return {
    id: WORKER_ID,
    name: "worker-one",
    platform: "linux",
    environment: "docker",
    pool_id: null,
    region: null,
    status: "ONLINE",
    capabilities: { browsers: ["chromium"] },
    resource_capacity: { cpu: 4 },
    resource_usage: { cpu: 1 },
    max_concurrency: 2,
    active_jobs: 1,
    worker_version: "0.1.0",
    protocol_version: "v1",
    last_heartbeat_at: secondsAgo(1),
    lease_expires_at: null,
    ...overrides,
  };
}

export function workflow(overrides = {}) {
  return {
    id: WORKFLOW_ID,
    name: "example.page_title",
    enabled: true,
    created_at: "2026-12-15T09:00:00Z",
    ...overrides,
  };
}

/** One version as the API returns it, including the fields the dashboard must not show. */
export function workflowVersion(overrides = {}) {
  return {
    id: "44444444-4444-4444-8444-444444444444",
    version: "1.0.0",
    package_ref: "PACKAGE-REF-HIDDEN",
    entrypoint: "ENTRYPOINT-HIDDEN",
    checksum: "CHECKSUM-HIDDEN",
    config_schema: { note: "CONFIG-SCHEMA-HIDDEN" },
    retry_safe: false,
    result_access: null,
    enabled: true,
    created_at: "2026-12-15T09:00:00Z",
    ...overrides,
  };
}

export function pool(overrides = {}) {
  return {
    id: POOL_ID,
    name: "pool-one",
    description: "General work",
    labels: { tier: "standard" },
    max_concurrency: 4,
    created_at: "2026-12-15T09:00:00Z",
    ...overrides,
  };
}

/** The version of a pool: like the API's, 32 hexadecimal digits in quotes that follow from what can be changed. */
export function poolEtag({ name, description, labels, max_concurrency }) {
  const content = JSON.stringify([name, description, Object.entries(labels ?? {}).sort(), max_concurrency]);
  return `"${createHash("sha256").update(content).digest("hex").slice(0, 32)}"`;
}

export const KEY_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";

export const SESSION_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";

/** One persistent browser session as the API answers it. */
export function browserSession(overrides = {}) {
  return {
    id: SESSION_ID,
    name: "portal-login",
    browser: "chromium",
    status: "available",
    workflows: ["example.page_title"],
    origins: ["https://portal.example.com"],
    worker_pool: null,
    regions: [],
    idle_timeout_seconds: 604800,
    created_at: "2026-12-20T09:00:00Z",
    expires_at: "2027-01-19T09:00:00Z",
    idle_expires_at: "2027-01-05T09:00:00Z",
    last_used_at: "2026-12-29T09:00:00Z",
    revoked_at: null,
    restore_failed_at: null,
    state_version: 3,
    current_job_id: null,
    ...overrides,
  };
}

/** One run of a session, as the history has it. */
export function sessionRun(overrides = {}) {
  return {
    job_id: JOB_ID,
    worker_id: WORKER_ID,
    status: "released",
    created_at: "2026-12-29T09:00:00Z",
    released_at: "2026-12-29T09:01:00Z",
    outcome: "saved",
    not_saved_reason: null,
    base_version: 2,
    saved_version: 3,
    ...overrides,
  };
}

/** One API key as the list has it. */
export function apiKey(overrides = {}) {
  return {
    id: KEY_ID,
    name: "nightly",
    key_prefix: "bf_Xk2p9QvLw0RtA",
    scopes: ["job:read", "job:write"],
    status: "active",
    created_at: "2026-12-15T09:00:00Z",
    last_used_at: null,
    expires_at: "2027-01-14T09:00:00Z",
    revoked_at: null,
    replaced_by_id: null,
    ...overrides,
  };
}

export function attempt(overrides = {}) {
  return {
    id: "55555555-5555-4555-8555-555555555555",
    attempt_number: 1,
    worker_id: WORKER_ID,
    status: "RUNNING",
    started_at: "2026-12-15T10:00:01Z",
    finished_at: null,
    error_code: "ATTEMPT_CODE",
    error_message: "attempt failed message",
    outcome_unknown: false,
    ...overrides,
  };
}

export function event(overrides = {}) {
  return {
    id: "66666666-6666-4666-8666-666666666666",
    event_type: "job.status_changed",
    source: "api",
    attempt_id: null,
    payload: { message: "<script>alert('x')</script>", to_status: "RUNNING" },
    created_at: "2026-12-15T10:00:02Z",
    ...overrides,
  };
}

export function artifact(overrides = {}) {
  return {
    id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    attempt_id: "55555555-5555-4555-8555-555555555555",
    artifact_type: "screenshot",
    content_type: "image/png",
    size_bytes: 48_213,
    checksum: "9f2c".repeat(16),
    created_at: "2026-12-15T10:00:04Z",
    download_withheld: false,
    ...overrides,
  };
}

/** `count` distinct rows built by `make(index)`. Ids are unique UUID-shaped strings. */
export function many(count, make) {
  return Array.from({ length: count }, (_, index) => {
    const suffix = String(index).padStart(12, "0");
    return make({ id: `00000000-0000-4000-8000-${suffix}`, index });
  });
}

export function envelope(status, code, requestId = "req-fake-1") {
  return {
    status,
    headers: { "X-Request-ID": requestId },
    body: { error: { code, message: "Safe message.", request_id: requestId, details: {} } },
  };
}

/** The API's answer to `GET /api/v1/jobs/stats`, as written in the plan of the job counts, with one job in an unknown state. */
export function jobStats(overrides = {}) {
  return {
    as_of: "2026-12-22T10:00:00Z",
    total: 200001,
    by_status: {
      QUEUED: 2032,
      DISPATCHED: 0,
      RUNNING: 113,
      CANCEL_REQUESTED: 0,
      RETRY_PENDING: 125,
      SUCCEEDED: 168039,
      FAILED: 17939,
      CANCELLED: 5844,
      TIMED_OUT: 5908,
    },
    other: 1,
    queued_by_reason: [
      { reason: "NO_FREE_CAPACITY", count: 1300 },
      { reason: null, count: 732 },
    ],
    ended: [
      { window_seconds: 3600, succeeded: 120, failed: 12, timed_out: 4, cancelled: 4 },
      { window_seconds: 86400, succeeded: 2800, failed: 300, timed_out: 100, cancelled: 100 },
    ],
    ...overrides,
  };
}

/** Returned by a handler to leave the request without an answer. */
export const NO_ANSWER = Symbol("no answer");

/**
 * A scripted stand-in for the control-plane API. `handler(url, request)` returns
 * `{status?, body, headers?}` or `NO_ANSWER`; every request is recorded, and any method other
 * than GET or a wrong bearer key is recorded as a violation the test can assert on.
 */
export async function startFakeApi(handler) {
  const state = { requests: [], violations: [], handler };
  const server = createServer((request, response) => {
    const url = new URL(request.url ?? "/", "http://fake");
    state.requests.push({ method: request.method, path: url.pathname, search: url.search });
    if (request.method !== "GET") {
      state.violations.push(`non-GET request: ${request.method} ${url.pathname}`);
    }
    if (request.headers.authorization !== `Bearer ${API_KEY}`) {
      state.violations.push(`bad authorization on ${url.pathname}`);
    }
    const result = state.handler(url, request) ?? envelope(404, "NOT_FOUND");
    if (result === NO_ANSWER) return;
    response.writeHead(result.status ?? 200, {
      "Content-Type": "application/json",
      ...(result.headers ?? {}),
    });
    response.end(typeof result.body === "string" ? result.body : JSON.stringify(result.body));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const address = server.address();
  return {
    url: `http://127.0.0.1:${address.port}`,
    state,
    async close() {
      server.closeAllConnections();
      await new Promise((resolve) => server.close(resolve));
    },
  };
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Parse limit/offset the way the real API does (limit 1-1000, offset >= 0); null means "422". */
function pagingOf(url) {
  const limitText = url.searchParams.get("limit");
  const offsetText = url.searchParams.get("offset");
  const limit = limitText === null ? 100 : Number(limitText);
  const offset = offsetText === null ? 0 : Number(offsetText);
  if (!Number.isInteger(limit) || limit < 1 || limit > 1000) return null;
  if (!Number.isInteger(offset) || offset < 0) return null;
  return { limit, offset };
}

function listResponse(url, items) {
  const paging = pagingOf(url);
  if (paging === null) return envelope(422, "VALIDATION_ERROR");
  return {
    body: {
      items: items.slice(paging.offset, paging.offset + paging.limit),
      limit: paging.limit,
      offset: paging.offset,
    },
  };
}

/** What the real API's stats route works out from the jobs. */
function statsOf(jobs) {
  const stateOf = (item) => (item.status === "CANCELED" ? "CANCELLED" : item.status);
  const count = (items, state) => items.filter((item) => stateOf(item) === state).length;
  const reasons = new Map();
  for (const item of jobs.filter((entry) => entry.status === "QUEUED")) {
    const reason = item.scheduling_reason ?? null;
    reasons.set(reason, (reasons.get(reason) ?? 0) + 1);
  }
  return {
    as_of: new Date().toISOString(),
    total: jobs.length,
    by_status: Object.fromEntries(JOB_STATES.map((state) => [state, count(jobs, state)])),
    other: jobs.filter((item) => !JOB_STATES.includes(stateOf(item))).length,
    queued_by_reason: [...reasons].map(([reason, total]) => ({ reason, count: total })).sort((a, b) => b.count - a.count),
    ended: [3600, 86400].map((window) => {
      const recent = jobs.filter((item) => Date.parse(resolveTime(item.updated_at)) >= Date.now() - window * 1000);
      return {
        window_seconds: window,
        succeeded: count(recent, "SUCCEEDED"),
        failed: count(recent, "FAILED"),
        timed_out: count(recent, "TIMED_OUT"),
        cancelled: count(recent, "CANCELLED"),
      };
    }),
  };
}

/**
 * Routes backed by a mutable dataset: `handler.data.jobs`, `.workers`, `.attempts`, `.events`, `.artifacts`,
 * `.jobDetail`, `.workflows`, `.versions` (of every workflow), `.pools`, `.keys`, `.sessions`, `.runs` (of every session). Like the real API it honours `limit` and `offset` (not on artifacts, which are not paged),
 * filters jobs by `status`, by `workflow_id` (the family id) and by `active_worker_id`, and answers 422 for an invalid value of any. Timestamps written with `secondsAgo(n)` are resolved per request.
 *
 * `.activeJobs` maps a job id to the id of the worker holding it now. It is separate from the jobs because the
 * real API's job rows do not say which worker has them. `.ignoresActiveWorker` makes the fake an older API, which
 * ignores `active_worker_id` and returns every job.
 *
 * `.jobs` is written oldest first, the order the real API lists by default. `order=newest` reverses the
 * filtered list before it is paged, and any value but `oldest` and `newest` is a 422. `.ignoresOrder` makes the
 * fake an older API, which ignores `order` and always lists the oldest first.
 *
 * A download link is given for every artifact in `.links` (its id to the address), and no other.
 *
 * `/jobs/<id>/result` gives the four fields of `.jobDetail` that belong to it. `.lacksResult` makes the fake an older
 * API, which has no such address.
 *
 * `/jobs/stats` is worked out from `.jobs`, unless `.stats` holds the body to send instead. `.asOf` is the time
 * on the database's clock in either case. `.lacksStats` makes the
 * fake an older API, which takes "stats" for a job id and answers 422.
 *
 * `/jobs/timeline` gives the runs of `.timeline` (`run()`), newest start first: those that go on, or ended within
 * `hours`. `.truncated` is what it says about runs it left out. `.lacksTimeline` makes the fake an older API, which takes
 * "timeline" for a job id and answers 422.
 */
export function makeHandler(initial = {}) {
  const data = {
    jobs: [job()],
    activeJobs: { [JOB_ID]: WORKER_ID },
    ignoresActiveWorker: false,
    ignoresOrder: false,
    stats: null,
    asOf: secondsAgo(0),
    lacksStats: false,
    lacksResult: false,
    timeline: [],
    truncated: false,
    lacksTimeline: false,
    workers: [worker()],
    attempts: [attempt()],
    events: [event()],
    artifacts: [],
    links: {},
    jobDetail: jobDetail(),
    workflows: [workflow()],
    versions: [workflowVersion()],
    pools: [pool()],
    keys: [apiKey()],
    sessions: [browserSession()],
    runs: [sessionRun()],
    ...initial,
  };
  function handler(url) {
    const path = url.pathname;
    if (path === "/api/v1/workers") {
      return listResponse(
        url,
        data.workers.map((item) => ({ ...item, last_heartbeat_at: resolveTime(item.last_heartbeat_at) })),
      );
    }
    const usageMatch = /^\/api\/v1\/workers\/([^/]+)\/usage-history$/.exec(path);
    if (usageMatch) return usageAnswer(data, usageMatch[1]);
    const workerMatch = /^\/api\/v1\/workers\/([^/]+)$/.exec(path);
    if (workerMatch) {
      const found = data.workers.find((item) => item.id === workerMatch[1]);
      if (!found) return envelope(404, "WORKER_NOT_FOUND");
      return { body: { ...found, last_heartbeat_at: resolveTime(found.last_heartbeat_at), ...placementOf(data, found) } };
    }
    if (path === "/api/v1/tenant/settings") return settingsAnswer(data);
    if (path === "/api/v1/worker-pools") return listResponse(url, data.pools);
    const poolMatch = /^\/api\/v1\/worker-pools\/([^/]+)$/.exec(path);
    if (poolMatch) {
      const found = data.pools.find((item) => item.id === poolMatch[1]);
      return found ? { body: found, headers: { ETag: poolEtag(found) } } : envelope(404, "WORKER_POOL_NOT_FOUND");
    }
    if (path === "/api/v1/api-keys") return listResponse(url, data.keys);
    if (path === "/api/v1/sessions") return listResponse(url, data.sessions);
    const sessionMatch = /^\/api\/v1\/sessions\/([^/]+)(\/history)?$/.exec(path);
    if (sessionMatch) {
      const found = data.sessions.find((item) => item.id === sessionMatch[1]);
      if (!found) return envelope(404, "SESSION_NOT_FOUND");
      return sessionMatch[2] ? listResponse(url, data.runs) : { body: found };
    }
    if (path === "/api/v1/workflows") return listResponse(url, data.workflows);
    const workflowMatch = /^\/api\/v1\/workflows\/([^/]+)$/.exec(path);
    if (workflowMatch) {
      const found = data.workflows.find((item) => item.id === workflowMatch[1]);
      return found ? { body: { ...found, versions: data.versions } } : envelope(404, "WORKFLOW_NOT_FOUND");
    }
    if (path === "/api/v1/jobs") {
      const status = url.searchParams.get("status");
      if (status !== null && !JOB_STATES.includes(status)) return envelope(422, "VALIDATION_ERROR");
      const family = url.searchParams.get("workflow_id");
      if (family !== null && !UUID.test(family)) return envelope(422, "VALIDATION_ERROR");
      const holder = data.ignoresActiveWorker ? null : url.searchParams.get("active_worker_id");
      if (holder !== null && !UUID.test(holder)) return envelope(422, "VALIDATION_ERROR");
      const order = data.ignoresOrder ? null : url.searchParams.get("order");
      if (order !== null && order !== "oldest" && order !== "newest") return envelope(422, "VALIDATION_ERROR");
      const found = data.jobs.filter(
        (item) =>
          (status === null || item.status === status) &&
          (family === null || item.workflow_family_id === family) &&
          (holder === null || data.activeJobs[item.id] === holder.toLowerCase()),
      );
      const answer = found.map((item) => ({
        ...item,
        created_at: resolveTime(item.created_at),
        ...("run_started_at" in item && { run_started_at: resolveTime(item.run_started_at) }), // an older API has none
      }));
      return listResponse(url, order === "newest" ? answer.reverse() : answer);
    }
    if (path === "/api/v1/jobs/stats") {
      return data.lacksStats ? envelope(422, "VALIDATION_ERROR") : { body: { ...(data.stats ?? statsOf(data.jobs)), as_of: resolveTime(data.asOf) } };
    }
    if (path === "/api/v1/jobs/timeline") return data.lacksTimeline ? envelope(422, "VALIDATION_ERROR") : timelineAnswer(url, data);
    const linkMatch = /^\/api\/v1\/artifacts\/([^/]+)\/download-url$/.exec(path);
    if (linkMatch) {
      const link = data.links[linkMatch[1]];
      return link ? { body: { url: link, expires_in_seconds: 300 } } : envelope(404, "ARTIFACT_NOT_FOUND");
    }
    const jobMatch = /^\/api\/v1\/jobs\/([^/]+)(\/attempts|\/events|\/artifacts|\/result)?$/.exec(path);
    if (jobMatch) {
      if (jobMatch[2] === "/result" && data.lacksResult) return undefined;
      if (jobMatch[1] !== data.jobDetail.id) return envelope(404, "JOB_NOT_FOUND");
      if (jobMatch[2] === "/attempts") return listResponse(url, data.attempts);
      if (jobMatch[2] === "/events") return listResponse(url, data.events);
      if (jobMatch[2] === "/artifacts") return { body: { items: data.artifacts } };
      if (jobMatch[2] === "/result") {
        const { id, status, result, result_withheld, result_access } = data.jobDetail;
        return { body: { job_id: id, status, result, result_withheld, result_access } };
      }
      return { body: data.jobDetail };
    }
    return undefined;
  }
  handler.data = data;
  return handler;
}

export const defaultHandler = makeHandler();

/** One run as the timeline has it: by default it began a minute ago and goes on. */
export function run(overrides = {}) {
  return {
    job_id: JOB_ID,
    attempt_number: 1,
    worker_id: WORKER_ID,
    workflow_name: "example.page_title",
    job_status: "RUNNING",
    status: "RUNNING",
    error_code: null,
    started_at: secondsAgo(60),
    finished_at: null,
    delivered_at: secondsAgo(61),
    ...overrides,
  };
}

function timelineAnswer(url, data) {
  const hours = Number(url.searchParams.get("hours") ?? 1);
  const limit = Number(url.searchParams.get("limit") ?? 2000);
  if (!Number.isInteger(hours) || hours < 1 || hours > 24) return envelope(422, "VALIDATION_ERROR");
  if (!Number.isInteger(limit) || limit < 1 || limit > 5000) return envelope(422, "VALIDATION_ERROR");
  const asOf = Date.parse(resolveTime(data.asOf));
  const since = asOf - hours * 3_600_000;
  const began = (item) => item.started_at ?? item.delivered_at ?? "";
  const items = data.timeline
    .map((item) => ({
      ...item,
      started_at: resolveTime(item.started_at),
      finished_at: resolveTime(item.finished_at),
      delivered_at: resolveTime(item.delivered_at),
    }))
    .filter((item) => item.finished_at === null || Date.parse(item.finished_at) >= since)
    .sort((a, b) => began(b).localeCompare(began(a)));
  return {
    body: {
      as_of: new Date(asOf).toISOString(),
      since: new Date(since).toISOString(),
      truncated: data.truncated || items.length > limit,
      items: items.slice(0, limit),
    },
  };
}

// The worker page: whether the worker can take a job, and its last 24 hours. Set on `handler.data`:
// `.placement` is the answer to send (null: an older API, which has no such field; unset: it can take jobs);
// `.usageHistory` is the body or a whole `envelope` to send (null: an older API, which has no such route).

function placementOf(data, found) {
  if (data.placement === null) return {};
  return { placement: data.placement ?? { can_take_jobs: true, reason: null, job_limit: found.max_concurrency } };
}

function usageAnswer(data, workerId) {
  if (data.usageHistory === null) return undefined;
  if (!data.workers.some((item) => item.id === workerId)) return envelope(404, "WORKER_NOT_FOUND");
  const answer = data.usageHistory ?? usageHistory();
  return "status" in answer ? answer : { body: answer };
}

/**
 * The API's answer to `GET /api/v1/workers/{id}/usage-history`: ten-minute stretches up to now, the oldest first.
 * `missing(ago)` leaves a stretch out, `ago` being how many stretches before the current one it is.
 */
export function usageHistory({ missing = () => false, ...values } = {}) {
  const now = Date.now();
  const current = Math.floor(now / 600_000);
  return {
    as_of: new Date(now).toISOString(),
    window_seconds: 86400,
    bucket_seconds: 600,
    items: Array.from({ length: 145 }, (_, index) => 144 - index)
      .filter((ago) => !missing(ago))
      .map((ago) => ({
        from: new Date((current - ago) * 600_000).toISOString(),
        cpu_avg: 0.3,
        cpu_max: 0.62,
        memory_avg: 0.44,
        memory_max: 0.47,
        active_jobs_max: 1,
        ...values,
      })),
  };
}

// The Settings page. `handler.data.settings` is the body or a whole `envelope` to send (null: an older API, which has no
// such route; unset: `tenantSettings()`).

/** The API's answer to `GET /api/v1/tenant/settings`. */
export function tenantSettings(overrides = {}) {
  return {
    max_concurrent_jobs: 10,
    artifact_retention: { days: 30, source: "tenant" },
    traces: { allowed: false, max_days: 7 },
    ...overrides,
  };
}

function settingsAnswer(data) {
  if (data.settings === null) return undefined;
  const answer = data.settings ?? tenantSettings();
  return "status" in answer ? answer : { body: answer };
}
