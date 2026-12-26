import assert from "node:assert/strict";
import test from "node:test";
import {
  API_KEY,
  JOB_ID,
  MISSING_ID,
  POOL_ID,
  WORKER_ID,
  WORKFLOW_ID,
  envelope,
  job,
  makeHandler,
  many,
  pool,
  secondsAgo,
  startFakeApi,
  worker,
} from "./support/fake-api.mjs";
import { startDashboard } from "./support/dashboard.mjs";
import { h1Count, testid, testids, titleOf, visibleText } from "./support/html.mjs";

const handler = makeHandler();
let failing = false;
let poolsFailing = false;
let jobsProblem = null;
let api;
let dashboard;

test.before(async () => {
  api = await startFakeApi((url, request) => {
    if (failing && url.pathname.startsWith("/api/v1/workers")) return envelope(500, "INTERNAL_ERROR", "req-500");
    if (poolsFailing && url.pathname.startsWith("/api/v1/worker-pools")) return envelope(500, "INTERNAL_ERROR", "req-500");
    if (jobsProblem && url.pathname === "/api/v1/jobs") return jobsProblem;
    return handler(url, request);
  });
  dashboard = await startDashboard({
    BROWSERFLEET_DASHBOARD_API_URL: api.url,
    BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
  });
});

test.after(async () => {
  await dashboard.stop();
  await api.close();
});

test.beforeEach(() => {
  failing = false;
  poolsFailing = false;
  jobsProblem = null;
  handler.data.jobs = [job()];
  handler.data.activeJobs = { [JOB_ID]: WORKER_ID };
  handler.data.ignoresActiveWorker = false;
  handler.data.workers = [worker()];
  handler.data.pools = [pool()];
});

test("the workers list shows status, platform, environment, capacity and heartbeat", { timeout: 90_000 }, async () => {
  const { status, body } = await dashboard.get("/workers");
  assert.equal(status, 200);
  assert.match(body, /worker-one/);
  assert.equal(testid(body, "worker-status"), "ONLINE");
  assert.equal(testid(body, "worker-platform"), "linux");
  assert.equal(testid(body, "worker-environment"), "docker");
  assert.equal(testid(body, "worker-capacity"), "1 / 2");
  assert.match(testid(body, "worker-heartbeat") ?? "", /^\d+ s ago$/);
  assert.equal(testid(body, "worker-heartbeat-stale"), undefined);
  assert.match(body, new RegExp(`href="/workers/${WORKER_ID}"`));
  assert.equal(api.state.requests.at(-1).search, "?limit=1000");
  assert.equal(h1Count(body), 1);
  assert.equal(titleOf(body), "Workers | BrowserFleet");
  assert.match(body, /<caption>Workers<\/caption>/);
  assert.match(body, /<th scope="col">Last heartbeat<\/th>/);
  assert.match(body, /class="table-wrap"/);
});

test("a recent heartbeat is fresh and an old one is marked stale", async () => {
  handler.data.workers = [
    worker({ id: "fresh", name: "fresh", last_heartbeat_at: secondsAgo(10) }),
    worker({ id: "old", name: "old", last_heartbeat_at: secondsAgo(120) }),
  ];
  const { body } = await dashboard.get("/workers");
  assert.deepEqual(testids(body, "worker-heartbeat-stale"), ["stale"], "only the 120 s heartbeat is stale");
  assert.match(testids(body, "worker-heartbeat")[1], /^(1[12]\d) s ago$|^2 min ago$/);
});

test("a never-heartbeated worker says never once and is not marked stale", async () => {
  handler.data.workers = [worker({ last_heartbeat_at: null, status: "REGISTERING" })];
  const { body } = await dashboard.get("/workers");
  assert.equal(testid(body, "worker-heartbeat"), "never");
  assert.equal(testid(body, "worker-heartbeat-stale"), undefined);
  assert.equal((visibleText(body).match(/never/g) ?? []).length, 1);
});

test("an unparsable heartbeat says invalid date, not never", async () => {
  handler.data.workers = [worker({ last_heartbeat_at: "yesterday-ish" })];
  const { body } = await dashboard.get("/workers");
  assert.equal(testid(body, "worker-heartbeat"), "invalid date");
  assert.equal(testid(body, "worker-heartbeat-stale"), "stale");
  assert.doesNotMatch(visibleText(body), /never/);
});

test("unknown statuses and null fields render as plain text and placeholders", async () => {
  handler.data.workers = [
    worker({ id: "n1", name: null, status: "BRAND_NEW", platform: null, max_concurrency: null, active_jobs: { x: 1 } }),
  ];
  const { status, body } = await dashboard.get("/workers");
  assert.equal(status, 200);
  assert.equal(testid(body, "worker-status"), "BRAND_NEW");
  assert.equal(testid(body, "worker-platform"), "—");
  assert.equal(testid(body, "worker-capacity"), "— / —");
  assert.match(body, /href="\/workers\/n1">n1<\/a>/, "a worker without a name is shown by its id");
  const text = visibleText(body);
  assert.doesNotMatch(text, /\bnull\b/);
  assert.doesNotMatch(text, /\[object Object\]/);
});

test("an empty worker list says so", async () => {
  handler.data.workers = [];
  const { body } = await dashboard.get("/workers");
  assert.match(body, /No workers are registered/);
});

test("the worker detail shows capabilities, versions and one heartbeat description", async () => {
  const { status, body } = await dashboard.get(`/workers/${WORKER_ID}`);
  assert.equal(status, 200);
  assert.match(body, /chromium/);
  assert.match(body, /0\.1\.0/);
  assert.equal(h1Count(body), 1);
  assert.equal(titleOf(body), `Worker ${WORKER_ID} | BrowserFleet`);
});

test("the worker detail handles never, invalid and null values", async () => {
  handler.data.workers = [worker({ last_heartbeat_at: null, worker_version: null, name: null, capabilities: "odd" })];
  let { status, body } = await dashboard.get(`/workers/${WORKER_ID}`);
  assert.equal(status, 200);
  assert.equal(testid(body, "worker-heartbeat"), "never");
  assert.equal((visibleText(body).match(/never/g) ?? []).length, 1);
  assert.doesNotMatch(visibleText(body), /\bnull\b/);
  assert.equal(h1Count(body), 1);

  handler.data.workers = [worker({ last_heartbeat_at: "garbage" })];
  ({ body } = await dashboard.get(`/workers/${WORKER_ID}`));
  assert.equal(testid(body, "worker-heartbeat"), "invalid date");
});

const ACTIVE_JOBS_REQUEST = `/api/v1/jobs?active_worker_id=${WORKER_ID}&limit=101`;

const poolRequests = (from) =>
  api.state.requests.slice(from).filter((request) => request.path.startsWith("/api/v1/worker-pools"));

test("the worker detail shows the pool's name and the region", async () => {
  handler.data.workers = [worker({ pool_id: POOL_ID, region: "eu-west" })];
  const before = api.state.requests.length;
  const { status, body } = await dashboard.get(`/workers/${WORKER_ID}`);
  assert.equal(status, 200);
  assert.equal(testid(body, "worker-pool"), "pool-one");
  assert.equal(testid(body, "worker-region"), "eu-west");
  assert.deepEqual(
    poolRequests(before).map((request) => request.path + request.search),
    [`/api/v1/worker-pools/${POOL_ID}`],
  );
});

test("a worker without a pool or region says none and asks for no pool", async () => {
  const before = api.state.requests.length;
  const { body } = await dashboard.get(`/workers/${WORKER_ID}`);
  assert.equal(testid(body, "worker-pool"), "none");
  assert.equal(testid(body, "worker-region"), "none");
  assert.deepEqual(poolRequests(before), []);
});

test("a pool that cannot be read or has no name is shown by its short id, with no problem panel", async () => {
  handler.data.workers = [worker({ pool_id: POOL_ID })];
  const cases = {
    error: () => (poolsFailing = true),
    missing: () => (handler.data.pools = []),
    unnamed: () => (handler.data.pools = [pool({ name: " " })]),
  };
  for (const [name, arrange] of Object.entries(cases)) {
    poolsFailing = false;
    arrange();
    const { status, body } = await dashboard.get(`/workers/${WORKER_ID}`);
    assert.equal(status, 200, name);
    assert.equal(testid(body, "worker-pool"), "77777777", name);
    assert.equal(testid(body, "problem-kind"), undefined, name);
    assert.match(body, /chromium/, name);
  }
});

test("a pool id that is not a UUID is never put in a request", async () => {
  for (const poolId of ["../workers", "7777", `${POOL_ID}/x`]) {
    handler.data.workers = [worker({ pool_id: poolId })];
    const before = api.state.requests.length;
    const { status, body } = await dashboard.get(`/workers/${WORKER_ID}`);
    assert.equal(status, 200, poolId);
    assert.equal(testid(body, "worker-pool"), poolId.slice(0, 8), poolId);
    assert.deepEqual(
      api.state.requests.slice(before).map((request) => request.path + request.search),
      [`/api/v1/workers/${WORKER_ID}`, ACTIVE_JOBS_REQUEST],
    );
  }
});

const jobRequests = (from) =>
  api.state.requests
    .slice(from)
    .filter((request) => request.path.startsWith("/api/v1/jobs"))
    .map((request) => request.path + request.search);

/** The ids of the jobs the page links to, in order. */
const linkedJobs = (body) => [...body.matchAll(/href="\/jobs\/([^"/?]+)"/g)].map((match) => match[1]);

test("the worker detail lists the jobs the worker holds now, each linking to its job", async () => {
  const cancelling = "00000000-0000-4000-8000-000000000001";
  const elsewhere = "00000000-0000-4000-8000-000000000002";
  const unnamed = "00000000-0000-4000-8000-000000000003";
  handler.data.jobs = [
    job(),
    job({ id: cancelling, status: "CANCEL_REQUESTED", attempt_count: 2 }),
    job({ id: elsewhere }),
    job({ id: unnamed, status: "DISPATCHED", workflow_name: null }),
  ];
  handler.data.activeJobs = {
    [JOB_ID]: WORKER_ID,
    [cancelling]: WORKER_ID,
    [elsewhere]: MISSING_ID,
    [unnamed]: WORKER_ID,
  };
  const before = api.state.requests.length;
  const { status, body } = await dashboard.get(`/workers/${WORKER_ID}`);
  assert.equal(status, 200);
  assert.deepEqual(jobRequests(before), [ACTIVE_JOBS_REQUEST]);
  assert.deepEqual(linkedJobs(body), [JOB_ID, cancelling, unnamed], "a job on another worker is not listed");
  assert.deepEqual(testids(body, "job-status"), ["Running", "Stopping", "Sent to worker"]);
  assert.match(body, /<caption>Active jobs<\/caption>/);
  assert.deepEqual(
    [...body.matchAll(/<th scope="col">([^<]*)<\/th>/g)].map((match) => match[1]),
    ["Job", "Workflow", "Status", "Attempts", "Created", "Updated"],
  );
  assert.equal((body.match(new RegExp(`href="/jobs\\?workflow_id=${WORKFLOW_ID}"`, "g")) ?? []).length, 2);
  assert.match(visibleText(body), /2 \/ 3/);
  assert.match(visibleText(body), /2026-12-15 10:00:05/);
  assert.equal(testid(body, "worker-capacity"), "1 / 2", "the count stays the worker's own");
});

test("a worker's jobs are listed beside its pool", async () => {
  handler.data.workers = [worker({ pool_id: POOL_ID })];
  const before = api.state.requests.length;
  const { body } = await dashboard.get(`/workers/${WORKER_ID}`);
  assert.equal(testid(body, "worker-pool"), "pool-one");
  assert.deepEqual(linkedJobs(body), [JOB_ID]);
  // The pool and the jobs are asked for together, so their order is not fixed.
  const [first, ...rest] = api.state.requests.slice(before).map((request) => request.path + request.search);
  assert.equal(first, `/api/v1/workers/${WORKER_ID}`);
  assert.deepEqual(rest.sort(), [ACTIVE_JOBS_REQUEST, `/api/v1/worker-pools/${POOL_ID}`]);
});

test("a worker with no active jobs says so without asking for them", async () => {
  handler.data.workers = [worker({ active_jobs: 0 })];
  const before = api.state.requests.length;
  const { body } = await dashboard.get(`/workers/${WORKER_ID}`);
  assert.match(visibleText(body), /Active jobs No active jobs\./);
  assert.deepEqual(jobRequests(before), []);
});

test("jobs are asked for when the count is missing, and an empty list is not an error", async () => {
  handler.data.workers = [worker({ active_jobs: null })];
  let before = api.state.requests.length;
  let { body } = await dashboard.get(`/workers/${WORKER_ID}`);
  assert.deepEqual(jobRequests(before), [ACTIVE_JOBS_REQUEST]);
  assert.deepEqual(linkedJobs(body), [JOB_ID]);

  // The job ended between the two requests: the count still says 1.
  handler.data.workers = [worker({ active_jobs: 1 })];
  handler.data.activeJobs = {};
  before = api.state.requests.length;
  ({ body } = await dashboard.get(`/workers/${WORKER_ID}`));
  assert.deepEqual(jobRequests(before), [ACTIVE_JOBS_REQUEST]);
  assert.match(visibleText(body), /Active jobs No active jobs\./);
  assert.equal(testid(body, "problem-kind"), undefined);
  assert.equal(testid(body, "worker-capacity"), "1 / 2");
});

test("a failed jobs request is reported in its card and leaves the rest of the page", async () => {
  const cases = {
    server: envelope(500, "INTERNAL_ERROR", "req-500"),
    forbidden: envelope(403, "INSUFFICIENT_SCOPE"),
    not_found: envelope(404, "NOT_FOUND"),
    invalid: { body: { items: "odd" } },
  };
  for (const [kind, problem] of Object.entries(cases)) {
    jobsProblem = problem;
    const { status, body } = await dashboard.get(`/workers/${WORKER_ID}`);
    assert.equal(status, 200, kind);
    assert.deepEqual(testids(body, "problem-kind"), [kind]);
    assert.match(visibleText(body), new RegExp(`Active jobs ${kind} `), "the problem is under the card's heading");
    assert.match(body, /<h1[^>]*>worker-one<\/h1>/, kind);
    assert.match(body, /chromium/, kind);
    assert.doesNotMatch(visibleText(body), /No active jobs/, kind);
  }
});

test("a list no worker could hold, from an API without the worker filter, gives a message and no rows", async () => {
  handler.data.ignoresActiveWorker = true;
  const cases = {
    "a finished job": [job(), job({ id: "00000000-0000-4000-8000-000000000001", status: "SUCCEEDED" })],
    "more jobs than a worker can hold": many(101, ({ id }) => job({ id })),
  };
  for (const [name, jobs] of Object.entries(cases)) {
    handler.data.jobs = jobs;
    const { status, body } = await dashboard.get(`/workers/${WORKER_ID}`);
    assert.equal(status, 200, name);
    assert.equal(
      testid(body, "active-jobs-unsupported"),
      "This API version cannot list a worker&#x27;s jobs. Upgrade the API.",
      name,
    );
    assert.deepEqual(linkedJobs(body), [], name);
    assert.doesNotMatch(visibleText(body), /No active jobs/, name);
    assert.match(body, /chromium/, name);
  }
});

test("a worker holding the most jobs it can has them all listed", async () => {
  handler.data.jobs = many(100, ({ id }) => job({ id }));
  handler.data.activeJobs = Object.fromEntries(handler.data.jobs.map(({ id }) => [id, WORKER_ID]));
  const { body } = await dashboard.get(`/workers/${WORKER_ID}`);
  assert.equal(linkedJobs(body).length, 100);
});

test("the fake API filters jobs by the worker holding them, like the real one", () => {
  const ask = (query) => handler(new URL(`http://fake/api/v1/jobs?${query}`));
  assert.deepEqual(ask(`active_worker_id=${WORKER_ID}`).body.items, [job()], "a row does not name its worker");
  assert.deepEqual(ask(`active_worker_id=${WORKER_ID}&status=QUEUED`).body.items, []);
  assert.deepEqual(ask(`active_worker_id=${MISSING_ID}`).body.items, []);
  assert.equal(ask("active_worker_id=nope").status, 422);
  handler.data.ignoresActiveWorker = true;
  assert.deepEqual(ask("active_worker_id=nope").body.items, [job()]);
});

test("worker pages keep a heading and the navigation when the API fails", async () => {
  failing = true;
  for (const page of ["/workers", `/workers/${WORKER_ID}`]) {
    const { status, body } = await dashboard.get(page);
    assert.equal(status, 200, page);
    assert.equal(testid(body, "problem-kind"), "server", page);
    assert.equal(h1Count(body), 1, page);
    assert.match(body, /<nav[^>]*aria-label="Main"/);
  }
});

test("a missing worker and a malformed id give a not-found page without calling the API", async () => {
  let before = api.state.requests.length;
  const missing = await dashboard.get(`/workers/${MISSING_ID}`);
  assert.equal(missing.status, 404);
  assert.deepEqual(
    api.state.requests.slice(before).map((request) => request.path),
    [`/api/v1/workers/${MISSING_ID}`],
    "no pool and no jobs are asked for",
  );
  before = api.state.requests.length;
  const malformed = await dashboard.get("/workers/not-a-uuid%2F..%2Fjobs");
  assert.equal(malformed.status, 404);
  assert.equal(api.state.requests.length, before);
});

test("only authenticated GET requests were sent", () => {
  assert(api.state.requests.length > 0, "the assertion below would be vacuous without requests");
  assert.deepEqual(api.state.violations, []);
});

test("a blank or whitespace-only worker name falls back to the id in the list and the detail heading", async () => {
  for (const name of ["", "   "]) {
    handler.data.workers = [worker({ id: WORKER_ID, name })];
    let { body } = await dashboard.get("/workers");
    assert.match(body, new RegExp(`href="/workers/${WORKER_ID}">${WORKER_ID}</a>`), `list, name ${JSON.stringify(name)}`);
    ({ body } = await dashboard.get(`/workers/${WORKER_ID}`));
    assert.match(body, new RegExp(`<h1[^>]*>${WORKER_ID}</h1>`), `detail, name ${JSON.stringify(name)}`);
  }
});

test("a missing value has a text alternative for screen readers", async () => {
  handler.data.workers = [worker({ platform: null, max_concurrency: null })];
  const { body } = await dashboard.get("/workers");
  assert.match(body, /<span aria-hidden="true">—<\/span><span class="visually-hidden">not available<\/span>/);
  assert.equal(testid(body, "worker-platform"), "—");
  assert.equal(testid(body, "worker-capacity"), "1 / —");
});

test("each heartbeat has a shape for its state, and stale is drawn quietly on a worker that is off", async () => {
  handler.data.workers = [
    worker({ id: "a", name: "a" }),
    worker({ id: "b", name: "b", last_heartbeat_at: secondsAgo(300) }),
    worker({ id: "c", name: "c", status: "OFFLINE", last_heartbeat_at: secondsAgo(300) }),
    worker({ id: "d", name: "d", status: "REGISTERING", last_heartbeat_at: null }),
    worker({ id: "e", name: "e", status: "DISABLED", last_heartbeat_at: secondsAgo(300) }),
    worker({ id: "f", name: "f", status: "ERROR", last_heartbeat_at: secondsAgo(300) }),
    worker({ id: "g", name: "g", status: "DRAINING", active_jobs: 1, last_heartbeat_at: secondsAgo(300) }),
    worker({ id: "h", name: "h", status: "DRAINING", active_jobs: 0, last_heartbeat_at: secondsAgo(300) }),
  ];
  const { body } = await dashboard.get("/workers");
  assert.deepEqual([...body.matchAll(/class="beat" data-state="([a-z]+)"/g)].map((match) => match[1]), [
    "fresh",
    "silent",
    "stale",
    "never",
    "stale",
    "stale",
    "silent",
    "stale",
  ]);
  // Quiet only for the two states that mean the worker is off, and for a draining one without jobs.
  assert.deepEqual(
    [...body.matchAll(/<strong class="warn( quietly)?"/g)].map((match) => match[1] ?? ""),
    ["", " quietly", " quietly", "", "", " quietly"],
  );
});

test("slots are drawn beside the capacity text, on the list and the detail page", async () => {
  handler.data.workers = [worker({ max_concurrency: 4, active_jobs: 1 })];
  for (const page of ["/workers", `/workers/${WORKER_ID}`]) {
    const { body } = await dashboard.get(page);
    assert.equal(testid(body, "worker-capacity"), "1 / 4", page);
    assert.equal((body.match(/class="slot busy"/g) ?? []).length, 1, page);
    assert.equal((body.match(/class="slot"/g) ?? []).length, 3, page);
  }
});

test("a hostile status gets the unknown pill and reaches no class or link", async () => {
  const hostile = '"><img src=x onerror=alert(1)>';
  handler.data.workers = [worker({ status: hostile, platform: hostile })];
  for (const page of ["/workers", `/workers/${WORKER_ID}`]) {
    const { body } = await dashboard.get(page);
    const markup = body.replace(/<script[\s\S]*?<\/script>/g, "");
    assert.equal(markup.includes("<img"), false, page);
    assert.doesNotMatch(markup, /(class|style|href)="[^"]*onerror/, page);
    assert.match(markup, /class="[^"]*border-dashed[^"]*"[^>]*data-testid="worker-status"/, page);
  }
});

test("the tab title of a missing worker says so, and a detail view reads the worker once", async () => {
  const count = () => api.state.requests.filter((request) => request.path === `/api/v1/workers/${WORKER_ID}`).length;
  const before = count();
  const found = await dashboard.get(`/workers/${WORKER_ID}`);
  assert.equal(titleOf(found.body), `Worker ${WORKER_ID} | BrowserFleet`);
  assert.equal(count() - before, 1, "the title and the page share one request");

  const missing = await dashboard.get(`/workers/${MISSING_ID}`, { rsc: true });
  assert.match(missing.body, /Not found \| BrowserFleet/);
  assert.doesNotMatch(missing.body, new RegExp(`Worker ${MISSING_ID} \\| BrowserFleet`));
});
