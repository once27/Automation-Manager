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
  usageHistory,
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
  handler.data.placement = undefined;
  handler.data.usageHistory = undefined;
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
const USAGE_REQUEST = `/api/v1/workers/${WORKER_ID}/usage-history`;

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
  assert.equal(testid(body, "worker-region"), "none set");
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
    const [first, ...rest] = api.state.requests.slice(before).map((request) => request.path + request.search);
    assert.equal(first, `/api/v1/workers/${WORKER_ID}`);
    assert.deepEqual(rest.sort(), [ACTIVE_JOBS_REQUEST, USAGE_REQUEST]);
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
  assert.match(body, /<caption>Jobs it holds now<\/caption>/);
  assert.deepEqual(
    [...body.matchAll(/<th scope="col">([^<]*)<\/th>/g)].map((match) => match[1]),
    ["Job", "Workflow", "Status", "Attempts", "Created", "Updated"],
  );
  assert.equal((body.match(new RegExp(`href="/jobs\\?workflow_id=${WORKFLOW_ID}"`, "g")) ?? []).length, 2);
  assert.match(visibleText(body), /2 \/ 3/);
  assert.match(visibleText(body), /2026-12-15 10:00:05/);
  assert.equal(testid(body, "worker-capacity"), "1 of 2", "the count stays the worker's own");
});

test("a worker's jobs are listed beside its pool", async () => {
  handler.data.workers = [worker({ pool_id: POOL_ID })];
  const before = api.state.requests.length;
  const { body } = await dashboard.get(`/workers/${WORKER_ID}`);
  assert.equal(testid(body, "worker-pool"), "pool-one");
  assert.deepEqual(linkedJobs(body), [JOB_ID]);
  // At most four requests a view. All but the first are sent together, so their order is not fixed.
  const [first, ...rest] = api.state.requests.slice(before).map((request) => request.path + request.search);
  assert.equal(first, `/api/v1/workers/${WORKER_ID}`);
  assert.deepEqual(rest.sort(), [ACTIVE_JOBS_REQUEST, `/api/v1/worker-pools/${POOL_ID}`, USAGE_REQUEST]);
});

test("a worker with no active jobs says so without asking for them", async () => {
  handler.data.workers = [worker({ active_jobs: 0 })];
  const before = api.state.requests.length;
  const { body } = await dashboard.get(`/workers/${WORKER_ID}`);
  assert.match(visibleText(body), /Jobs it holds now No jobs\./);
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
  assert.match(visibleText(body), /Jobs it holds now No jobs\./);
  assert.equal(testid(body, "problem-kind"), undefined);
  assert.equal(testid(body, "worker-capacity"), "1 of 2");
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
    assert.match(visibleText(body), new RegExp(`Jobs it holds now ${kind} `), "the problem is under the card's heading");
    assert.match(body, /<h1[^>]*>worker-one<\/h1>/, kind);
    assert.match(body, /chromium/, kind);
    assert.doesNotMatch(visibleText(body), /No jobs\./, kind);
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
    assert.doesNotMatch(visibleText(body), /No jobs\./, name);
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
    "no pool, jobs or history are asked for",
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
    assert.equal(testid(body, "worker-capacity"), page === "/workers" ? "1 / 4" : "1 of 4", page);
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

/** The page without its scripts, where the text of a page is repeated for React. */
const markupOf = (body) => body.replace(/<script[\s\S]*?<\/script>/g, "");
const detail = async () => (await dashboard.get(`/workers/${WORKER_ID}`)).body;

test("three charts show the last 24 hours, each with a sentence that says the same", async () => {
  handler.data.placement = { can_take_jobs: true, reason: null, job_limit: 2 };
  const body = await detail();
  assert.deepEqual(testids(body, "chart-says"), [
    "Average 30%, highest 62%.",
    "Average 44%, highest 47%.",
    "At most 1 of 2 at once. The line shows the most in each 10 minutes.",
  ]);
  assert.match(body, /role="img" aria-label="CPU, last 24 hours\. Average 30%, highest 62%\."/);
  assert.equal((body.match(/class="chart-average" d="M0\.0 /g) ?? []).length, 3, "the lines start 24 hours ago");
  assert.doesNotMatch(body, /class="chart-gap"/);
  assert.doesNotMatch(markupOf(body), /NaN/);
});

test("a stretch without readings is drawn as a gap and named in the sentence", async () => {
  handler.data.usageHistory = usageHistory({ missing: (ago) => ago >= 60 && ago < 66 });
  let body = await detail();
  assert.equal(testids(body, "chart-says")[0], "Average 30%, highest 62%. No readings for 1 h 0 min.");
  assert.match(visibleText(body), /highest no readings/, "the legend uses the same words");
  assert.equal((body.match(/class="chart-gap"/g) ?? []).length, 3, "one in each chart");
  assert.equal((body.match(/class="chart-average" d="M[^"]*M[^"]*"/g) ?? []).length, 3, "no line runs across it");

  // One reading only is missing for an hour: the other charts have no gap.
  const partly = usageHistory();
  for (const bucket of partly.items.slice(60, 66)) Object.assign(bucket, { cpu_avg: null, cpu_max: null });
  handler.data.usageHistory = partly;
  body = await detail();
  assert.equal(testids(body, "chart-says")[0], "Average 30%, highest 62%. No readings for 1 h 0 min.");
  assert.equal(testids(body, "chart-says")[1], "Average 44%, highest 47%.");
  assert.equal((body.match(/class="chart-gap"/g) ?? []).length, 1);

  // Samples came in, but without a CPU reading.
  handler.data.usageHistory = usageHistory({ cpu_avg: null, cpu_max: null });
  body = await detail();
  assert.equal(testids(body, "chart-says")[0], "No readings in the last 24 hours.");
  assert.equal(testids(body, "chart-says")[1], "Average 44%, highest 47%.");
  assert.equal((body.match(/class="chart-gap"/g) ?? []).length, 1);
});

test("a connected worker that sends no readings is not said to send no reports", async () => {
  handler.data.workers = [worker({ last_heartbeat_at: secondsAgo(5), resource_usage: {} })];
  handler.data.usageHistory = usageHistory({ missing: () => true });
  const body = await detail();
  assert.equal(testid(body, "history-empty"), "No CPU or memory readings in the last 24 hours.");
  assert.doesNotMatch(visibleText(body), /no reports/i);
  assert.doesNotMatch(body, /<svg[^>]*role="img"/);
  assert.equal(testid(body, "load-title"), "How busy the machine is now");
  assert.equal(testid(body, "load-cpu"), "not reported");
  assert.match(visibleText(body), /Last heard from \d+ s ago\./);
});

test("a history that cannot be read is reported in its card and leaves the rest of the page", async () => {
  const cases = {
    forbidden: envelope(403, "INSUFFICIENT_SCOPE"),
    not_found: envelope(404, "WORKER_NOT_FOUND"),
    server: envelope(500, "INTERNAL_ERROR", "req-500"),
    invalid: { items: "odd" },
  };
  for (const [kind, answer] of Object.entries(cases)) {
    handler.data.usageHistory = answer;
    const body = await detail();
    assert.deepEqual(testids(body, "problem-kind"), [kind]);
    assert.match(visibleText(body), new RegExp(`Last 24 hours ${kind} `), "the problem is under the card's heading");
    assert.equal(testid(body, "history-unsupported"), undefined, kind);
    assert.match(testid(body, "worker-answer"), /^Yes/, kind);
    assert.deepEqual(linkedJobs(body), [JOB_ID], kind);
  }
});

test("an older API without the history or the answer gets a sentence for each, and the page stays", async () => {
  handler.data.usageHistory = null;
  handler.data.placement = null;
  const body = await detail();
  assert.equal(
    testid(body, "history-unsupported"),
    "This API version does not record a worker&#x27;s load. Upgrade the API.",
  );
  assert.equal(
    testid(body, "placement-unsupported"),
    "This API version does not say whether a worker can take a job. Upgrade the API.",
  );
  assert.equal(testid(body, "worker-answer"), undefined);
  assert.equal(testid(body, "problem-kind"), undefined);
  assert.equal(testid(body, "worker-status"), "ONLINE");
  assert.equal(testid(body, "worker-capacity"), "1 of 2");
});

test("the page says whether the worker can take a job, and why not", async () => {
  handler.data.workers = [worker({ max_concurrency: 8, active_jobs: 1 })];
  let body = await detail();
  assert.equal(testid(body, "worker-answer"), "Yes, 7 more jobs.");
  const answers = {
    DISABLED: "No. It was disabled.",
    DRAINING: "No. It was told to drain.",
    ERROR: "No. It reported an error.",
    NOT_CONNECTED: "No. It is not connected.",
    UNSUPPORTED_VERSION: "No. Its version is too old to be given jobs.",
    OFFERS_NOTHING: "No. It offers no browser, mode, session type or workflow now.",
    FULL: "Not now. All 4 slots are in use.",
    POOL_FULL: "Not now. Its pool already runs as many jobs as it may.",
    TENANT_LIMIT_REACHED: "Not now. Your organization already runs as many jobs as it may.",
  };
  for (const [reason, answer] of Object.entries(answers)) {
    handler.data.placement = { can_take_jobs: false, reason, job_limit: 4 };
    body = await detail();
    assert.equal(testid(body, "worker-answer"), answer, reason);
    assert(testid(body, "worker-why"), reason);
    assert.equal(markupOf(body).includes(reason), false, `${reason} itself is not shown`);
  }
  // The scheduler's limit is the one that counts; the registered one is named beside it.
  assert.equal(testid(body, "worker-capacity"), "1 of 4");
  assert.equal(testid(body, "worker-slots"), "4 (registered for 8)");
});

test("a reason the dashboard does not know is not echoed", async () => {
  handler.data.placement = { can_take_jobs: false, reason: "BRAND_NEW_REASON", job_limit: 4 };
  const body = await detail();
  assert.equal(testid(body, "worker-answer"), "No.");
  assert.match(testid(body, "worker-why"), /Upgrade the dashboard/);
  assert.equal(markupOf(body).includes("BRAND_NEW_REASON"), false);
});

test("the load is in percent, and that of a worker that is gone is called its last report", async () => {
  handler.data.workers = [worker({ resource_usage: { cpu: 0.344, memory: 0.61 } })];
  let body = await detail();
  assert.equal(testid(body, "load-title"), "How busy the machine is now");
  assert.equal(testid(body, "load-cpu"), "34%");
  assert.equal(testid(body, "load-memory"), "61%");

  handler.data.workers = [
    worker({ status: "OFFLINE", last_heartbeat_at: secondsAgo(3 * 3600 + 60), resource_usage: { cpu: 7 } }),
  ];
  handler.data.placement = { can_take_jobs: false, reason: "NOT_CONNECTED", job_limit: 2 };
  body = await detail();
  assert.equal(testid(body, "load-title"), "Load at its last report, 3 h ago");
  assert.equal(testid(body, "load-cpu"), "not reported", "a share above 1 is no reading");
  assert.match(testid(body, "worker-why"), /^It was last heard from 3 h ago\./);
});

test("a drained worker that was stopped is no alarm on its page, unless it still holds jobs", async () => {
  const drained = (active_jobs) => [worker({ status: "DRAINING", active_jobs, last_heartbeat_at: secondsAgo(4000) })];
  const mark = (body) => /class="beat" data-state="([a-z]+)"/.exec(body)?.[1];
  handler.data.workers = drained(0);
  const stopped = await detail();
  assert.equal(mark(stopped), "stale");
  assert.match(stopped, /class="warn quietly"> stale</);
  handler.data.workers = drained(1);
  const holding = await detail();
  assert.equal(mark(holding), "silent");
  assert.match(holding, /class="warn"> stale</);
});

test("what the worker offers is in words, and what the page does not know is shown as sent", async () => {
  handler.data.workers = [
    worker({
      capabilities: {
        browsers: ["chromium", "newbrowser"],
        execution_modes: ["headless"],
        session_modes: ["ephemeral"],
        workflow_tags: { odd: true },
        workflows: [
          { name: "invoice", version: "2.0.0" },
          { name: "price", version: "1.4.0" },
          { name: "invoice", version: "2.1.0" },
        ],
        features: ["job.lease"],
        max_concurrency: 2,
        sample_extra: "shown as sent",
      },
      resource_capacity: { cpu_cores: 8, memory_mb: 16384, gpu: 1 },
      resource_usage: { cpu: 0.1, memory: 0.2 },
    }),
  ];
  const body = await detail();
  assert.equal(testid(body, "worker-kind"), "Linux, in a container");
  assert.equal(testid(body, "worker-size"), "8 CPU cores, 16 GB memory");
  assert.equal(testid(body, "offers-browsers"), "Chromium, newbrowser");
  assert.equal(testid(body, "offers-modes"), "Headless (no visible window)");
  assert.equal(testid(body, "offers-no-headed"), undefined, "said of Windows workers only");
  assert.equal(testid(body, "offers-sessions"), "Temporary (nothing is kept after a job)");
  assert.deepEqual(testids(body, "offers-workflow"), ["invoice: 2.0.0, 2.1.0", "price: 1.4.0"]);
  assert.equal(testid(body, "offers-tags"), "not readable, see “Also reported”");
  assert.deepEqual(testids(body, "offers-other"), [
    "workflow_tags: {\n  &quot;odd&quot;: true\n}",
    "sample_extra: &quot;shown as sent&quot;",
    "resource_capacity.gpu: 1",
  ]);
});

test("a Windows worker without headed mode says why that can be", async () => {
  handler.data.workers = [
    worker({
      platform: "windows",
      environment: "windows_native",
      max_concurrency: 1,
      active_jobs: 0,
      capabilities: { execution_modes: ["headless"] },
    }),
  ];
  const body = await detail();
  assert.equal(testid(body, "worker-answer"), "Yes, 1 job, headless only.");
  assert.match(testid(body, "offers-no-headed"), /desktop is locked/);
});

test("the raw report is on the page, closed", async () => {
  const body = await detail();
  const raw = /<details([^>]*)><summary[^>]*>Everything the worker reported, as sent<\/summary><pre[^>]*data-testid="worker-raw"[^>]*>([^<]*)<\/pre><\/details>/.exec(body);
  assert(raw, "the JSON is inside the <details>");
  assert.doesNotMatch(raw[1], /open/);
  assert.deepEqual(JSON.parse(raw[2].replaceAll("&quot;", '"')), {
    capabilities: { browsers: ["chromium"] },
    resource_capacity: { cpu: 4 },
    resource_usage: { cpu: 1 },
  });
});

test("hostile text from a worker reaches no tag, class, style, link or label", async () => {
  const hostile = '"><img src=x onerror=alert(1)>';
  handler.data.workers = [
    worker({
      name: hostile,
      platform: hostile,
      environment: hostile,
      region: hostile,
      worker_version: hostile,
      protocol_version: hostile,
      lease_expires_at: hostile,
      last_heartbeat_at: hostile,
      capabilities: {
        browsers: [hostile],
        execution_modes: [hostile],
        session_modes: [hostile],
        workflow_tags: [hostile],
        workflows: [{ name: hostile, version: hostile }],
        [hostile]: hostile,
      },
      resource_capacity: { [hostile]: hostile },
      resource_usage: { cpu: hostile, memory: hostile },
    }),
  ];
  handler.data.placement = { can_take_jobs: false, reason: hostile, job_limit: hostile };
  const markup = markupOf(await detail());
  assert.match(markup, /onerror/, "the text itself is shown");
  assert.equal(markup.includes("<img"), false);
  for (const [tag] of markup.matchAll(/<[a-z][^>]*>/gi)) assert.doesNotMatch(tag, /onerror/);
});
