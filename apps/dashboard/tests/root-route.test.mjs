import assert from "node:assert/strict";
import test from "node:test";
import { API_KEY, JOB_STATES, browserSession, envelope, job, jobStats, makeHandler, many, run, secondsAgo, startFakeApi, worker } from "./support/fake-api.mjs";
import { startDashboard } from "./support/dashboard.mjs";
import { ask } from "./support/hosts.mjs";
import { h1Count, testid, testids, titleOf, visibleText } from "./support/html.mjs";

let api;
let dashboard;
const handler = makeHandler();

const workers = (count, make) => many(count, ({ id, index }) => worker({ ...make(index), id, name: `w${index}` }));
const jobs = (count, make) => many(count, ({ id, index }) => job({ ...make(index), id }));

test.before(async () => {
  api = await startFakeApi(handler);
  dashboard = await startDashboard({
    BROWSERFLEET_DASHBOARD_API_URL: api.url,
    BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
  });
});

test.beforeEach(() => {
  handler.data.stats = null;
  handler.data.lacksStats = false;
  handler.data.ignoresOrder = false;
  handler.data.asOf = secondsAgo(0);
  handler.data.timeline = [];
  handler.data.truncated = false;
  handler.data.lacksTimeline = false;
  handler.data.sessions = [];
});

test.after(async () => {
  await dashboard.stop();
  await api.close();
});

test("the overview shows worker counts by status, an other bucket and totals", { timeout: 90_000 }, async () => {
  handler.data.workers = [
    worker({ id: "w1", status: "ONLINE" }),
    worker({ id: "w2", status: "ONLINE" }),
    worker({ id: "w3", status: "BUSY" }),
    worker({ id: "w4", status: "BRAND_NEW_STATUS" }),
    worker({ id: "w5", status: null }),
  ];
  handler.data.jobs = [
    job({ id: "j1", status: "RUNNING" }),
    job({ id: "j2", status: "QUEUED" }),
    job({ id: "j3", status: "QUEUED" }),
  ];
  const { status, body } = await dashboard.get("/");
  assert.equal(status, 200);
  assert.equal(testid(body, "worker-count-ONLINE"), "2");
  assert.equal(testid(body, "worker-count-BUSY"), "1");
  assert.equal(testid(body, "worker-count-OFFLINE"), "0");
  assert.equal(testid(body, "worker-count-OTHER"), "2", "unknown and null statuses are counted, not dropped");
  assert.equal(testid(body, "worker-count-TOTAL"), "5");
  assert.equal(testid(body, "job-count-RUNNING"), "1");
  assert.equal(testid(body, "job-count-QUEUED"), "2");
  assert.equal(testid(body, "job-count-FAILED"), "0");
  assert.equal(testid(body, "job-count-OTHER"), "0");
  assert.equal(testid(body, "job-count-TOTAL"), "3");
  for (const state of JOB_STATES) assert.notEqual(testid(body, `job-count-${state}`), undefined, `${state} missing`);
  assert.equal(body.includes("BRAND_NEW_STATUS"), false, "an unknown status string is not echoed as a label");
  assert.doesNotMatch(body, /Dashboard foundation is ready\./);
});

test("the overview has one h1, a page title and a labelled navigation", async () => {
  const { body } = await dashboard.get("/");
  assert.equal(h1Count(body), 1);
  assert.equal(titleOf(body), "Overview | BrowserFleet");
  assert.match(body, /<nav[^>]*aria-label="Main"/);
});

/** The number under every job figure of the page, by test id. */
const jobFigures = (body) =>
  Object.fromEntries(
    [...JOB_STATES, "OTHER", "TOTAL"].map((name) => [name, testid(body, `job-count-${name}`)]),
  );

test("job counts above 1000 are exact and nothing says that jobs were sampled", async () => {
  handler.data.workers = [];
  handler.data.jobs = jobs(2500, (index) => ({ status: index < 1200 ? "QUEUED" : "FAILED" }));
  let { body } = await dashboard.get("/");
  assert.equal(testid(body, "job-count-QUEUED"), "1,200");
  assert.equal(testid(body, "job-count-FAILED"), "1,300");
  assert.equal(testid(body, "job-count-OTHER"), "0");
  assert.equal(testid(body, "job-count-TOTAL"), "2,500");
  assert.deepEqual(testids(body, "look"), ["1,200 jobs wait, and no worker is online"]);
  assert.doesNotMatch(visibleText(body), /oldest 1000|at least|\d\+/);

  handler.data.stats = jobStats();
  ({ body } = await dashboard.get("/"));
  assert.deepEqual(jobFigures(body), {
    QUEUED: "2,032",
    DISPATCHED: "0",
    RUNNING: "113",
    CANCEL_REQUESTED: "0",
    RETRY_PENDING: "125",
    SUCCEEDED: "168,039",
    FAILED: "17,939",
    CANCELLED: "5,844",
    TIMED_OUT: "5,908",
    OTHER: "1",
    TOTAL: "200,001",
  });
  assert.equal(testid(body, "jobs-running"), "113 jobs are running.");
});

test("the last day is told by its share of successes, with the last hour in one line and cancelled jobs apart", async () => {
  handler.data.workers = [];
  handler.data.stats = jobStats();
  let { body } = await dashboard.get("/");
  assert.equal(testid(body, "finished-total"), "3,200 jobs");
  assert.equal(testid(body, "finished-share"), "88% succeeded");
  assert.equal(testid(body, "finished-day"), "2,800 succeeded · 300 failed · 100 timed out");
  assert.match(testid(body, "finished-note"), /^100 cancelled jobs are not counted\. Last hour: 120 of 136 succeeded\. /);

  handler.data.stats = null;
  handler.data.jobs = [
    job({ id: "j1", status: "SUCCEEDED", updated_at: secondsAgo(60) }),
    job({ id: "j2", status: "FAILED", updated_at: secondsAgo(7200) }),
    job({ id: "j3", status: "CANCELLED", updated_at: secondsAgo(60) }),
    job({ id: "j4", status: "RUNNING", updated_at: secondsAgo(60) }),
  ];
  ({ body } = await dashboard.get("/"));
  assert.equal(testid(body, "finished-share"), "50% succeeded");
  assert.match(testid(body, "finished-note"), /^1 cancelled job is not counted\. Last hour: 1 of 1 succeeded\. /);

  handler.data.jobs = [];
  ({ body } = await dashboard.get("/"));
  assert.equal(testid(body, "finished-total"), "0 jobs");
  assert.equal(testid(body, "finished-share"), "No job finished", "no share of nothing");
  assert.match(testid(body, "finished-note"), /^Last hour: none finished\. /);
});

test("with an API that cannot count jobs the page says so, and shows the fleet and the oldest queued job but no job number", async () => {
  handler.data.workers = [worker({ id: UUID(1), name: "still-here" })];
  handler.data.jobs = [job({ id: UUID(7), status: "QUEUED", created_at: secondsAgo(1), scheduling_reason: "NO_FREE_CAPACITY" })];
  handler.data.lacksStats = true;
  let { status, body } = await dashboard.get("/");
  assert.equal(status, 200);
  assert.equal(h1Count(body), 1);
  assert.equal(headline(body), "Overview", "it cannot say that nothing needs anybody");
  assert.equal(testid(body, "problem-kind"), undefined);
  assert.equal(visibleText(body).split("This API version cannot count jobs. Upgrade the API.").length - 1, 1);
  assert.equal(testid(body, "workers-answer"), "1 of 1 worker answers.");
  assert.match(body, /still-here/);
  assert.match(body, new RegExp(`href="/jobs/${UUID(7)}"`));
  const noJobNumbers = () => {
    assert.doesNotMatch(body, /data-testid="(job-count|jobs-running|ended|finished|reason-|looked-at)/);
    assert.doesNotMatch(visibleText(body), /Nothing needs you|waiting to retry|to be tried again|Finished in|Why they wait/);
  };
  noJobNumbers();
  handler.data.jobs = [];
  ({ body } = await dashboard.get("/"));
  assert.match(body, /No jobs are waiting for a worker\./);
  noJobNumbers();

  handler.data.workers = [];
  handler.data.jobs = [job({ id: UUID(7), status: "QUEUED" })];
  ({ body } = await dashboard.get("/"));
  assert.equal(headline(body), "At least 1 thing needs you");
  assert.deepEqual(testids(body, "look"), ["Jobs wait, and no worker is online"]);
});

test("only the stats route's own answer counts as an older API", async () => {
  handler.data.workers = [];
  handler.data.jobs = [];
  handler.data.lacksStats = true;
  try {
    for (const [failing, code, kind] of [
      ["/api/v1/workers", 403, "forbidden"],
      ["/api/v1/jobs", 500, "server"],
    ]) {
      api.state.handler = (url) => (url.pathname === failing ? envelope(code, "SOME_CODE") : handler(url));
      const { body } = await dashboard.get("/");
      assert.equal(testid(body, "problem-kind"), kind, failing);
      assert.doesNotMatch(body, /cannot count jobs/);
    }
    handler.data.lacksStats = false;
    api.state.handler = (url) => (url.pathname === "/api/v1/workers" ? envelope(422, "VALIDATION_ERROR") : handler(url));
    const { body } = await dashboard.get("/");
    assert.equal(testid(body, "problem-kind"), "server");
    assert.doesNotMatch(body, /cannot count jobs/);
  } finally {
    api.state.handler = handler;
  }
});

test("a count that is missing, negative, fractional or text is an invalid response, not 0", async () => {
  handler.data.workers = [];
  handler.data.jobs = [];
  const { by_status: states, ended } = jobStats();
  for (const [name, change] of [
    ["missing", { by_status: { ...states, RUNNING: undefined } }],
    ["negative", { total: -1 }],
    ["fractional", { queued_by_reason: [{ reason: null, count: 1.5 }] }],
    ["text", { ended: [{ ...ended[0], failed: "12" }, ended[1]] }],
  ]) {
    handler.data.stats = jobStats(change);
    const { body } = await dashboard.get("/");
    assert.equal(testid(body, "problem-kind"), "invalid", name);
    assert.equal(testid(body, "job-count-RUNNING"), undefined, name);
  }
});

test("worker counts are marked as capped when the worker list is full", async () => {
  handler.data.jobs = [];
  handler.data.workers = workers(1000, (index) => ({ status: index < 600 ? "ONLINE" : "OFFLINE" }));
  let { body } = await dashboard.get("/");
  assert.equal(testid(body, "worker-count-ONLINE"), "600+");
  assert.equal(testid(body, "worker-count-OFFLINE"), "400+");
  assert.equal(testid(body, "worker-count-BUSY"), "0+");
  assert.equal(testid(body, "worker-count-TOTAL"), "1000+");
  assert.equal(headline(body), "Overview", "not every worker is known, so nothing is ruled out");
  assert.equal(testid(body, "workers-answer"), "600 of the 1000 oldest workers answer.");
  handler.data.workers = workers(1000, (index) => (index === 7 ? { last_heartbeat_at: secondsAgo(240) } : {}));
  ({ body } = await dashboard.get("/"));
  assert.equal(headline(body), "At least 1 thing needs you");
  handler.data.workers = workers(999, () => ({ status: "ONLINE" }));
  ({ body } = await dashboard.get("/"));
  assert.equal(testid(body, "worker-count-ONLINE"), "999");
  assert.equal(testid(body, "worker-count-TOTAL"), "999");
});

test("an empty fleet shows zeros and no placeholder question marks", async () => {
  handler.data.workers = [];
  handler.data.jobs = [];
  const { body } = await dashboard.get("/");
  assert.equal(testid(body, "worker-count-TOTAL"), "0");
  assert.equal(testid(body, "job-count-TOTAL"), "0");
  assert.doesNotMatch(visibleText(body), /\?/);
});

test("without a worker the page says how to get one, calls nothing well and draws no empty timeline", async () => {
  handler.data.workers = [];
  handler.data.jobs = [];
  let { body } = await dashboard.get("/");
  assert.equal(headline(body), "Overview");
  assert.equal(testid(body, "no-workers"), "No workers are registered yet");
  assert.match(visibleText(body), /with the command provision-worker and then starts it/);
  assert.equal(testid(body, "looked-at"), undefined, "no green check");
  assert.match(testid(body, "timeline-empty"), /^No worker, so no run\./);
  assert.doesNotMatch(body, /class="ov-(rows|axis)/);
  assert.match(body, /No job in line/);

  handler.data.jobs = [job({ status: "QUEUED" })];
  ({ body } = await dashboard.get("/"));
  assert.equal(headline(body), "1 thing needs you", "a job waits");
  assert.notEqual(testid(body, "no-workers"), undefined);

  handler.data.jobs = [];
  handler.data.workers = [worker({ id: UUID(1), active_jobs: 0 })];
  ({ body } = await dashboard.get("/?span=6"));
  assert.equal(testid(body, "no-workers"), undefined);
  assert.equal(testid(body, "timeline-empty"), "No job ran in the last 6 hours.");
  assert.match(body, /class="ov-tl idle"/);
  assert.match(body, /class="ov-rows/, "the worker keeps its row");

  handler.data.workers = [worker({ id: UUID(1), status: "OFFLINE", active_jobs: 0, last_heartbeat_at: secondsAgo(7200) })];
  ({ body } = await dashboard.get("/"));
  assert.equal(testid(body, "timeline-empty"), "No job ran in the last hour.");
  assert.doesNotMatch(body, /class="ov-(rows|axis)/, "no axis without a row");
  assert.match(body, /href="\/\?span=24"/, "a longer time can still be chosen");
});

test("the overview makes exactly seven calls", async () => {
  handler.data.workers = [];
  handler.data.jobs = [];
  await dashboard.get("/");
  api.state.requests.length = 0;
  await dashboard.get("/");
  // No `order` on the jobs call: the oldest queued jobs need the API's default, oldest first.
  assert.deepEqual(api.state.requests.map(({ path, search }) => path + search).sort(), [
    "/api/v1/jobs/stats",
    "/api/v1/jobs/timeline?hours=1&limit=2000",
    "/api/v1/jobs?status=FAILED&limit=5&order=newest",
    "/api/v1/jobs?status=QUEUED&limit=6",
    "/api/v1/jobs?status=TIMED_OUT&limit=5&order=newest",
    "/api/v1/sessions?limit=1000",
    "/api/v1/workers?limit=1000",
  ]);
});

test("the dashboard only sends authenticated GET requests", async () => {
  await dashboard.get("/");
  assert(api.state.requests.length > 0);
  assert.deepEqual(api.state.violations, []);
});

test("job states outside the known nine are counted as other and in the total", async () => {
  handler.data.workers = [];
  handler.data.jobs = [
    job({ id: "j1", status: "QUEUED" }),
    job({ id: "j2", status: "BRAND_NEW_STATE" }),
    job({ id: "j3", status: "BRAND_NEW_STATE" }),
    job({ id: "j4", status: null }),
  ];
  let { body } = await dashboard.get("/");
  assert.equal(testid(body, "job-count-QUEUED"), "1");
  assert.equal(testid(body, "job-count-OTHER"), "3", "unknown and null statuses are counted, not dropped");
  assert.equal(testid(body, "job-count-TOTAL"), "4");
  assert.match(testid(body, "other-jobs"), /^3 more jobs are in a state this dashboard does not know/);

  // A later API that knows more states: `other` leaves them out, the page still counts them as unknown.
  const { by_status: states } = jobStats();
  handler.data.stats = jobStats({
    total: 200008,
    by_status: { ...states, BRAND_NEW_STATE: 7 },
    queued_by_reason: [
      { reason: "BRAND_NEW_REASON", count: 2000 },
      { reason: "OTHER_NEW_REASON", count: 32 },
    ],
  });
  ({ body } = await dashboard.get("/"));
  assert.equal(testid(body, "job-count-OTHER"), "8");
  assert.equal(testid(body, "job-count-TOTAL"), "200,008");
  assert.deepEqual(testids(body, "reason-label"), ["other reason"]);
  assert.deepEqual(testids(body, "reason-count"), ["2,032"]);
  for (const rsc of [false, true]) {
    assert.doesNotMatch((await dashboard.get("/", { rsc })).body, /BRAND_NEW|OTHER_NEW/, `unknown text is not sent, rsc=${rsc}`);
  }
});

const UUID = (n) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const headline = (body) => visibleText(/<h1[^>]*>([\s\S]*?)<\/h1>/.exec(body)[1]).trim();

test("the heading counts what needs a look, and each entry leads to its page", async () => {
  handler.data.workers = [
    worker({ id: UUID(1), name: "fine" }),
    worker({ id: UUID(2), name: "quiet-one", status: "BUSY", last_heartbeat_at: secondsAgo(240) }),
    worker({ id: UUID(3), name: "broken-one", status: "ERROR", active_jobs: 0 }),
    worker({ id: UUID(4), name: "stopped", status: "OFFLINE", last_heartbeat_at: secondsAgo(7200) }),
  ];
  handler.data.jobs = [job({ id: "j1", status: "RUNNING" }), job({ id: "j2", status: "QUEUED" })];
  handler.data.stats = jobStats();
  let { body } = await dashboard.get("/");
  assert.equal(headline(body), "3 things need you");
  assert.deepEqual(testids(body, "look"), [
    "broken-one reports an error",
    "16 jobs failed or timed out in the last hour",
    "quiet-one has gone quiet",
  ]);
  assert.deepEqual([...body.matchAll(/class="ov-pin (bad|warn)">(\d)</g)].map(([, tone, n]) => `${n} ${tone}`), ["1 bad", "2 bad", "3 warn"]);
  assert.match(body, /class="ov-pin warn small"[^>]*title="3\. quiet-one has gone quiet"/, "the worker's row has the same number");
  assert.match(body, /class="late"[^>]*>Quiet</);
  assert.match(body, /class="bad"[^>]*>Error</);
  const text = visibleText(body);
  assert.match(text, /last heard from 4 min ago; 1 job is still assigned to it/);
  assert.match(text, /of 136 that ended, cancelled ones not counted/);
  assert.match(body, new RegExp(`href="/workers/${UUID(2)}"[^>]*>Open the worker<`));
  assert.match(body, /href="\/jobs\?status=FAILED"[^>]*>See failed jobs</);
  assert.equal(testid(body, "workers-answer"), "2 of 4 workers answer.");
  assert.equal(testid(body, "looked-at"), undefined);

  handler.data.workers = [worker()];
  handler.data.stats = null;
  ({ body } = await dashboard.get("/"));
  assert.equal(headline(body), "Nothing needs you");
  assert.deepEqual(testids(body, "look"), []);
  assert.match(testid(body, "looked-at"), /A worker that goes offline is listed on this page for 24 hours but not counted/);
  assert.equal(testid(body, "offline-count"), undefined, "none went offline");
  assert.equal(testid(body, "jobs-running"), "1 job is running.");
});

test("a quiet draining worker needs a look only while it holds jobs, and its card keeps saying Draining", async () => {
  handler.data.jobs = [];
  const draining = (n, active_jobs) =>
    worker({ id: UUID(n), name: `drain-${n}`, status: "DRAINING", active_jobs, last_heartbeat_at: secondsAgo(7200) });
  handler.data.workers = [worker({ id: UUID(1) }), draining(2, 0)];
  let { body } = await dashboard.get("/");
  assert.equal(headline(body), "Nothing needs you");
  assert.deepEqual(testids(body, "fleet-status").sort(), ["Draining", "Online"]);
  assert.doesNotMatch(body, /class="ov-row[^"]* quiet"/);
  assert.match(body, />Closed|class="ov-tile gone"/, "it is not called free");

  handler.data.workers = [worker({ id: UUID(1) }), draining(2, 0), draining(3, 2)];
  ({ body } = await dashboard.get("/"));
  assert.equal(headline(body), "1 thing needs you");
  assert.deepEqual(testids(body, "look"), ["drain-3 is draining and has gone quiet"]);
  assert.match(body, /class="[^"]*\bov-lead\b/, "alone at the top it is filled, though its number is amber");
  assert.match(visibleText(body), /last heard from 2 h ago; 2 jobs are still assigned to it/);
  assert.deepEqual(testids(body, "fleet-status"), ["Draining", "Draining", "Online"], "the one with jobs first");
});

test("workers that went offline in the last 24 hours are listed, the latest first, without an alarm", async () => {
  handler.data.jobs = [];
  const off = (n, name, seconds, change = {}) =>
    worker({ id: UUID(n), name, status: "OFFLINE", active_jobs: 0, last_heartbeat_at: secondsAgo(seconds), ...change });
  handler.data.workers = [
    worker({ id: UUID(1), name: "fine" }),
    off(2, "crashed", 7200, { active_jobs: 1 }),
    off(3, "just-stopped", 10),
    off(4, "drained", 10_800, { status: "DRAINING" }),
    off(5, "long-gone", 90_000),
    off(6, "never-seen", 0, { last_heartbeat_at: null }),
    off(7, "switched-off", 7200, { status: "DISABLED" }),
  ];
  let { body } = await dashboard.get("/");
  assert.deepEqual(testids(body, "offline-worker"), ["just-stopped", "crashed", "drained"]);
  const details = testids(body, "offline-detail");
  assert.match(details[0], /^last heard from \d+ s ago$/);
  assert.equal(details[1], "last heard from 2 h ago; 1 job is still assigned to it");
  assert.equal(details[2], "last heard from 3 h ago; it is set to drain");
  assert.equal(testid(body, "offline-count"), "3 workers");
  assert.match(testid(body, "offline-note"), /still offline\. BrowserFleet does not know why/);
  assert.match(body, new RegExp(`href="/workers/${UUID(2)}"[^>]*>Open the worker<`));
  assert.equal(testid(body, "offline-more"), undefined);
  assert.equal(headline(body), "Nothing needs you");
  assert.deepEqual(testids(body, "look"), []);
  assert.match(body, /data-testid="fleet-status"[^>]*>Offline</, "it stays visible");
  assert.doesNotMatch(body, /class="[^"]*\b(?:bad|late|warn)\b[^"]*"[^>]*>Offline</);
  assert.doesNotMatch(body, /class="ov-row tied/);

  // On the database's clock, which is a day ahead of this machine's, nobody was heard from lately.
  handler.data.asOf = secondsAgo(-86_500);
  ({ body } = await dashboard.get("/"));
  assert.deepEqual(testids(body, "offline-worker"), []);
});

test("many workers that went offline are counted, not all named", async () => {
  handler.data.jobs = [];
  const gone = (count) => workers(count, (index) => ({ status: "OFFLINE", active_jobs: 0, last_heartbeat_at: secondsAgo(100 + index) }));
  handler.data.workers = gone(8);
  let { body } = await dashboard.get("/");
  assert.deepEqual(testids(body, "offline-worker"), ["w0", "w1", "w2", "w3", "w4"]);
  assert.equal(testid(body, "offline-count"), "8 workers");
  assert.equal(testid(body, "offline-more"), "and 3 more workers");

  handler.data.workers = gone(1000);
  ({ body } = await dashboard.get("/"));
  assert.equal(testid(body, "offline-count"), "at least 1000 workers");
});

test("ages are measured on the database's clock, and without it nothing is said to be well", async () => {
  // The database's clock is ten minutes behind this machine's.
  handler.data.asOf = secondsAgo(600);
  handler.data.jobs = [];
  handler.data.workers = [worker({ id: UUID(1), last_heartbeat_at: secondsAgo(605) })];
  let { body } = await dashboard.get("/");
  assert.equal(headline(body), "Nothing needs you");
  assert.equal(testid(body, "workers-answer"), "1 of 1 worker answers.");
  handler.data.workers = [worker({ id: UUID(1), last_heartbeat_at: secondsAgo(840) })];
  ({ body } = await dashboard.get("/"));
  assert.equal(headline(body), "1 thing needs you");
  assert.match(visibleText(body), /last heard from 4 min ago/);

  handler.data.lacksStats = true;
  ({ body } = await dashboard.get("/"));
  assert.equal(headline(body), "At least 1 thing needs you", "this machine's clock stands in");
  handler.data.workers = [worker({ id: UUID(1) })];
  ({ body } = await dashboard.get("/"));
  assert.equal(headline(body), "Overview");
});

test("many quiet workers are counted, not all named, and a worker's name is only text", async () => {
  handler.data.jobs = [];
  handler.data.workers = many(8, ({ id, index }) => worker({ id, name: `<b>w${index}</b>`, last_heartbeat_at: secondsAgo(240) }));
  const { body } = await dashboard.get("/");
  assert.equal(headline(body), "8 things need you");
  assert.equal(testids(body, "look").length, 4);
  assert.equal(testid(body, "looks-more"), "and 4 more");
  const all = (await dashboard.get("/?needs=all")).body;
  assert.equal(testids(all, "look").length, 8);
  assert.equal(testid(all, "looks-more"), undefined);
  assert.equal(body.includes("<b>w0</b>"), false);
});

test("the newest failed and timed out jobs are listed with their reason and when they were submitted", async () => {
  handler.data.workers = [];
  const failed = (n, minutes, change = {}) =>
    job({ id: UUID(n), status: "FAILED", workflow_name: `flow-${n}`, created_at: secondsAgo(minutes * 60), last_error_code: "WORKFLOW_ERROR", ...change });
  handler.data.jobs = [
    failed(1, 90),
    failed(2, 50, { status: "TIMED_OUT", last_error_code: "JOB_TIMEOUT" }),
    failed(3, 40, { last_error_code: "<b>BRAND_NEW_CODE</b>" }),
    failed(4, 30, { last_error_code: undefined }),
    failed(5, 20, { status: "TIMED_OUT", last_error_code: null }),
    failed(6, 10, { last_error_code: "WORKER_LOST" }),
  ];
  let { body } = await dashboard.get("/");
  assert.match(body, new RegExp(`href="/jobs/${UUID(6)}"[^>]*>flow-6<`));
  assert.equal(body.includes("flow-1<"), false, "five at most, the newest");
  assert.deepEqual(testids(body, "failure-reason"), [
    "Its worker stopped answering.",
    "Timed out.",
    "Failed.",
    "The run ended with an error this page does not know.",
    "It reached its time limit or its deadline and was stopped.",
  ]);
  assert.match(visibleText(body), /submitted 10 min ago/);
  assert.match(testid(body, "reason-note"), /last attempt, which is not always what ended the job/);
  for (const rsc of [false, true]) {
    assert.doesNotMatch((await dashboard.get("/", { rsc })).body, /BRAND_NEW_CODE/, `rsc=${rsc}`);
  }

  handler.data.ignoresOrder = true;
  ({ body } = await dashboard.get("/"));
  assert.equal(testid(body, "failures-problem"), "This API version cannot list the newest first. Upgrade the API.");
  assert.deepEqual(testids(body, "failure-reason"), []);

  handler.data.ignoresOrder = false;
  handler.data.jobs = [];
  ({ body } = await dashboard.get("/"));
  assert.match(body, /No job that is still listed has failed or timed out\./);
});

test("when the failed jobs cannot be loaded, only their card says so", async () => {
  handler.data.workers = [worker()];
  handler.data.jobs = [job()];
  try {
    api.state.handler = (url) =>
      url.searchParams.get("status") === "TIMED_OUT" ? envelope(500, "INTERNAL_ERROR") : handler(url);
    const { body } = await dashboard.get("/");
    assert.equal(testid(body, "problem-kind"), undefined);
    assert.equal(testid(body, "failures-problem"), "These jobs could not be loaded.");
    assert.equal(testid(body, "job-count-RUNNING"), "1");
  } finally {
    api.state.handler = handler;
  }
});

test("the fleet shows silent workers first, clamps slots and links only real ids", async () => {
  handler.data.jobs = [];
  handler.data.workers = [
    worker({ id: UUID(1), name: "fine", max_concurrency: 2 ** 31 - 1, active_jobs: 3 }),
    worker({ id: "not-a-uuid", name: "odd-id", status: "BRAND_NEW_STATUS" }),
    worker({ id: UUID(2), name: "quiet-one", last_heartbeat_at: secondsAgo(240) }),
  ];
  const { body } = await dashboard.get("/");
  const cards = body.split('data-testid="fleet-card"').slice(1);
  assert.equal(cards.length, 3);
  assert.match(cards[0], /quiet-one/);
  assert.match(cards[0], />last seen 4 min ago</);
  const tiles = (card) => (card.split("</article>")[0].match(/class="ov-tile[ "]/g) ?? []).length;
  assert.deepEqual(testids(body, "fleet-status"), ["Quiet", "Online", "Other / unknown"]);
  assert.equal(tiles(cards[0]), 2);
  assert.doesNotMatch(cards[0].split("</article>")[0], />No job</, "a quiet worker has no free browser");
  assert.match(cards[1], /fine/);
  assert.match(visibleText(`<a ${cards[1].split("</article>")[0]}`), /3 of 100 busy/, "the scheduler gives no worker more than 100");
  assert.equal(tiles(cards[1]), 3, "too many to draw, so only those with a job");
  assert.equal(body.includes("BRAND_NEW_STATUS"), false);
  assert.match(body, new RegExp(`href="/workers/${UUID(1)}"`));
  assert.doesNotMatch(body, /href="\/workers\/not-a-uuid"/);
});

test("a worker that offers less than it is registered for shows only the browsers that get jobs", async () => {
  handler.data.jobs = [];
  handler.data.workers = [worker({ id: UUID(1), name: "less", max_concurrency: 4, active_jobs: 2, capabilities: { browsers: ["chromium"], max_concurrency: 2 } })];
  const { body } = await dashboard.get("/");
  const card = body.split('data-testid="fleet-card"')[1].split("</article>")[0];
  assert.equal((card.match(/class="ov-tile[ "]/g) ?? []).length, 2);
  assert.doesNotMatch(card, />No job</);
  assert.match(visibleText(`<a ${card}`), /all 2 busy/);
});

test("many quiet workers do not push another trouble out of the first four, and what is left leads to where it is", async () => {
  handler.data.jobs = [];
  handler.data.workers = many(45, ({ id, index }) => worker({ id, name: `w${index}`, last_heartbeat_at: secondsAgo(240) }));
  handler.data.sessions = many(3, ({ id, index }) => browserSession({ id, name: `s${index}`, status: "needs_reset" }));
  handler.data.stats = jobStats();
  let { body } = await dashboard.get("/");
  assert.deepEqual(testids(body, "look"), [
    "16 jobs failed or timed out in the last hour",
    "w0 has gone quiet",
    "w1 has gone quiet",
    "The saved login s0 needs a reset",
  ]);
  assert.match(body, /href="\/\?needs=all"[^>]*>and 45 more</);
  ({ body } = await dashboard.get("/?needs=all"));
  assert.equal(testids(body, "look").length, 40);
  const numbers = [...body.matchAll(/class="ov-pin (?:bad|warn) small"[^>]*>(\d+)</g)].map(([, n]) => Number(n));
  assert(numbers.length > 0 && Math.max(...numbers) <= 40, "a worker has a number only if its entry is on the page");
  assert.deepEqual(testids(body, "looks-more"), ["and 7 more workers", "and 2 more saved logins"]);
  assert.match(body, /href="\/workers"[^>]*>and 7 more workers</);
  assert.match(body, /href="\/sessions"[^>]*>and 2 more saved logins</);
});

test("the fleet draws at most 48 workers and says how many are left out", async () => {
  handler.data.jobs = [];
  handler.data.workers = many(54, ({ id, index }) => worker({ id, name: `w${index}` }));
  let { body } = await dashboard.get("/");
  assert.equal(body.split('data-testid="fleet-card"').length - 1, 48);
  assert.equal(testid(body, "fleet-more"), "and 6 more");
  handler.data.workers = [];
  ({ body } = await dashboard.get("/"));
  assert.match(body, /No workers are registered/);
  assert.equal(testid(body, "fleet-more"), undefined);
});

test("the oldest queued job and the waiting reasons are shown", async () => {
  handler.data.workers = [];
  handler.data.jobs = [
    job({ id: UUID(7), status: "QUEUED", created_at: secondsAgo(300), scheduling_reason: "NO_FREE_CAPACITY" }),
    job({ id: UUID(8), status: "QUEUED", scheduling_reason: "NO_FREE_CAPACITY" }),
    job({ id: UUID(9), status: "QUEUED", scheduling_reason: "<b>BRAND_NEW_REASON</b>" }),
  ];
  let { body } = await dashboard.get("/");
  assert.match(body, new RegExp(`href="/jobs/${UUID(7)}"[^>]*>the oldest was submitted 5 min ago<`));
  assert.deepEqual(testids(body, "reason-label"), ["no free capacity", "other reason"]);
  assert.deepEqual(testids(body, "reason-count"), ["2", "1"]);
  assert.equal(body.includes("BRAND_NEW_REASON"), false);
  handler.data.jobs = [];
  ({ body } = await dashboard.get("/"));
  assert.doesNotMatch(visibleText(body), /the oldest was submitted|Why they wait/);
  assert.deepEqual(testids(body, "reason-label"), []);
});

test("waiting reason counts above 1000 are exact and add up to the queued jobs", async () => {
  handler.data.workers = [];
  handler.data.jobs = jobs(2500, (index) => ({ status: "QUEUED", scheduling_reason: index < 1400 ? "NO_FREE_CAPACITY" : null }));
  const { body } = await dashboard.get("/");
  assert.deepEqual(testids(body, "reason-label"), ["no free capacity", "not checked yet"]);
  assert.deepEqual(testids(body, "reason-count"), ["1,400", "1,100"]);
  assert.equal(testid(body, "job-count-QUEUED"), "2,500");
  assert.doesNotMatch(visibleText(body), /oldest 1000/);
});

const clips = (body) => [...body.matchAll(/<(a|span) class="ov-clip([^"]*)"([^>]*)>/g)].map(([, tag, look, rest]) => ({ tag, look: look.trim(), rest }));

test("the timeline draws one block for each run, in the words and the colour of how it ended", async () => {
  handler.data.jobs = [];
  handler.data.workers = [worker({ id: UUID(1), name: "alpha", max_concurrency: 2, active_jobs: 1 })];
  const ended = (n, from, to, change) =>
    run({ job_id: UUID(n), worker_id: UUID(1), started_at: secondsAgo(from), finished_at: secondsAgo(to), status: "SUCCEEDED", job_status: "SUCCEEDED", ...change });
  handler.data.timeline = [
    run({ job_id: UUID(10), worker_id: UUID(1), started_at: secondsAgo(125) }),
    ended(11, 900, 780, {}),
    ended(12, 1500, 1380, { status: "FAILED", job_status: "FAILED", error_code: "<b>BRAND_NEW_CODE</b>" }),
    ended(13, 2000, 1880, { status: "TIMED_OUT", job_status: "TIMED_OUT", error_code: "JOB_TIMEOUT" }),
    ended(14, 2600, 2480, { status: "CANCELLED", job_status: "CANCELLED" }),
    ended(15, 3000, 2880, { status: "LOST", job_status: "SUCCEEDED", error_code: "WORKER_LOST" }),
    ended(16, 3400, 3280, { status: "BRAND_NEW_STATUS" }),
  ];
  const { body } = await dashboard.get("/");
  assert.equal(testid(body, "timeline-problem"), undefined);
  assert.equal(testid(body, "timeline-notes"), undefined);
  const found = clips(body);
  const of = (n) => found.find(({ rest }) => rest.includes(`/jobs/${UUID(n)}`));
  assert.equal(found.length, 7);
  assert.deepEqual([10, 11, 12, 13, 14, 15, 16].map((n) => of(n).look), ["running", "", "failed", "late", "cancelled", "failed", ""]);
  assert.match(of(11).rest, /title="example\.page_title on alpha: succeeded after 2m 0s, \d\d:\d\d to \d\d:\d\d UTC\."/);
  assert.match(of(12).rest, /failed after [^"]*an error this page does not know\./);
  assert.match(of(13).rest, /timed out after [^"]*It reached its time limit/);
  assert.match(of(15).rest, /was lost with its worker[^"]*A later run of the job succeeded\./);
  // Only trouble and what runs now is a stop for the Tab key.
  assert.deepEqual([10, 11, 12, 13, 14, 15, 16].map((n) => /tabindex="-1"/i.test(of(n).rest)), [false, true, false, false, true, false, true]);
  for (const rsc of [false, true]) {
    assert.doesNotMatch((await dashboard.get("/", { rsc })).body, /BRAND_NEW/, `rsc=${rsc}`);
  }

  // The same run is the tile of a browser of the worker, and the other browser is free.
  const card = body.split('data-testid="fleet-card"')[1].split("</article>")[0];
  assert.match(card, new RegExp(`href="/jobs/${UUID(10)}"`));
  assert.match(visibleText(`<a ${card}`), /2:0\d/);
  assert.equal((card.match(/>No job</g) ?? []).length, 1);
});

test("a run that cannot be placed is said, and a browser is not called free when the API counts more jobs", async () => {
  handler.data.jobs = [];
  handler.data.workers = [worker({ id: UUID(1), max_concurrency: 3, active_jobs: 2 })];
  handler.data.truncated = true;
  handler.data.timeline = [
    run({ job_id: UUID(10), worker_id: UUID(1), status: "DISPATCHED", started_at: null, delivered_at: null }),
    run({ job_id: UUID(11), worker_id: UUID(99) }),
    run({ job_id: UUID(12), worker_id: null }),
  ];
  const { body } = await dashboard.get("/");
  const notes = testid(body, "timeline-notes");
  assert.match(notes, /^Only the 3 runs that started last are here/);
  assert.match(notes, /1 run without a time is not drawn\./);
  assert.match(notes, /2 runs of workers that are not listed here are not drawn\./);
  const card = visibleText(`<a ${body.split('data-testid="fleet-card"')[1].split("</article>")[0]}`);
  assert.match(card, /On its way/);
  assert.match(card, /Busy/);
  assert.equal(card.split("No job").length - 1, 1);
});

test("an API without a timeline is said in one line, and the rest of the page still works", async () => {
  handler.data.workers = [worker({ id: UUID(1), name: "alpha", max_concurrency: 2, active_jobs: 1 })];
  handler.data.jobs = [job({ id: UUID(7), status: "QUEUED", scheduling_reason: "NO_FREE_CAPACITY" })];
  handler.data.lacksTimeline = true;
  let { body } = await dashboard.get("/");
  assert.match(testid(body, "timeline-problem"), /^This API version has no timeline\./);
  assert.equal(testid(body, "problem-kind"), undefined);
  assert.equal(clips(body).length, 0);
  assert.match(body, /class="ov-tile busy"[^>]*>Busy</);
  assert.match(body, /class="ov-tile free"[^>]*>No job</);
  assert.equal(testid(body, "queue-reason"), "No free capacity");
  try {
    api.state.handler = (url) => (url.pathname === "/api/v1/jobs/timeline" ? envelope(500, "INTERNAL_ERROR") : handler(url));
    ({ body } = await dashboard.get("/"));
    assert.equal(testid(body, "timeline-problem"), "The timeline could not be loaded.");
    assert.equal(testid(body, "job-count-QUEUED"), "1");
  } finally {
    api.state.handler = handler;
  }
});

test("the length of the timeline and the counts of ended jobs are choices in the address", async () => {
  handler.data.stats = jobStats();
  let { body } = await dashboard.get("/");
  assert.deepEqual(["succeeded", "failed", "timed-out"].map((name) => testid(body, `ended-${name}`)), ["120", "12", "4"]);
  assert.match(body, /href="\/\?ended=24h"/);
  api.state.requests.length = 0;
  ({ body } = await dashboard.get("/?ended=24h&span=24"));
  assert.deepEqual(["succeeded", "failed", "timed-out"].map((name) => testid(body, `ended-${name}`)), ["2,800", "300", "100"]);
  assert.match(body, /href="\/\?ended=24h&amp;span=6"/, "the other choice is kept");
  const asked = () => api.state.requests.filter(({ path }) => path === "/api/v1/jobs/timeline").at(-1).search;
  assert.equal(asked(), "?hours=24&limit=5000");
  for (const odd of ["7", "-1", "<b>", "24&span=6"]) {
    await dashboard.get(`/?span=${odd}`);
    assert.equal(asked(), "?hours=1&limit=2000", odd);
  }
});

test("a saved login that needs a reset needs somebody; whoever may not read sessions is not bothered", async () => {
  handler.data.jobs = [];
  handler.data.workers = [worker()];
  handler.data.sessions = [
    browserSession({ id: UUID(1), name: "fine" }),
    browserSession({ id: UUID(2), name: "broken", status: "needs_reset", restore_failed_at: new Date(Date.now() - 300_000).toISOString() }),
  ];
  let { body } = await dashboard.get("/");
  assert.equal(headline(body), "1 thing needs you");
  assert.deepEqual(testids(body, "look"), ["The saved login broken needs a reset"]);
  assert.match(visibleText(body), /a run could not open it 5 min ago/);
  assert.match(body, new RegExp(`href="/sessions/${UUID(2)}"[^>]*>Open the session<`));
  try {
    for (const answer of [envelope(403, "INSUFFICIENT_SCOPE"), envelope(404, "NOT_FOUND"), undefined]) {
      api.state.handler = (url) => (url.pathname === "/api/v1/sessions" ? answer : handler(url));
      ({ body } = await dashboard.get("/"));
      assert.equal(headline(body), "Nothing needs you");
      assert.equal(testid(body, "problem-kind"), undefined);
      assert.doesNotMatch(testid(body, "looked-at"), /saved logins/, "it does not claim to have checked them");
      assert.equal(testid(body, "sessions-unchecked"), undefined);
    }
    for (const answer of [envelope(500, "INTERNAL_ERROR"), { body: { items: "odd" } }]) {
      api.state.handler = (url) => (url.pathname === "/api/v1/sessions" ? answer : handler(url));
      ({ body } = await dashboard.get("/"));
      assert.equal(headline(body), "Overview", "nothing is ruled out");
      assert.equal(testid(body, "sessions-unchecked"), "Saved logins could not be checked.");
      assert.equal(testid(body, "looked-at"), undefined);
      assert.equal(testid(body, "problem-kind"), undefined, "the rest of the page is there");
    }
  } finally {
    api.state.handler = handler;
  }
});

test("a list of saved logins that is cut rules nothing out", async () => {
  handler.data.jobs = [];
  handler.data.workers = [worker()];
  const logins = (count) => many(count, ({ id }) => browserSession({ id }));
  handler.data.sessions = logins(1000);
  let { body } = await dashboard.get("/");
  assert.equal(headline(body), "Overview");
  assert.equal(testid(body, "sessions-unchecked"), "Only the 1000 oldest saved logins were checked.");
  assert.equal(testid(body, "looked-at"), undefined);
  handler.data.sessions[5].status = "needs_reset";
  ({ body } = await dashboard.get("/"));
  assert.equal(headline(body), "At least 1 thing needs you");
  handler.data.sessions = logins(999);
  ({ body } = await dashboard.get("/"));
  assert.equal(headline(body), "Nothing needs you");
  assert.equal(testid(body, "sessions-unchecked"), undefined);
});

test("failures set aside come back when there are clearly more, and in another tenant, and nothing is called well meanwhile", async () => {
  const [hour, day] = jobStats().ended;
  // A fixed time, so that no full hour passes during the test.
  const failed = (count) => jobStats({ ended: [{ ...hour, succeeded: 0, failed: count, timed_out: 0 }, day] });
  handler.data.asOf = "2026-12-22T10:20:00Z";
  handler.data.jobs = [];
  handler.data.workers = [worker({ id: UUID(1), last_heartbeat_at: "2026-12-22T10:19:59Z" })];
  handler.data.stats = failed(3);
  const { body: first } = await dashboard.get("/");
  const key = /name="key" value="([^"]+)"/.exec(first)[1];
  assert.match(first, /title="Set aside: hide this in this browser\. It comes back at the next full hour \(UTC\)/);
  assert.equal(testid(first, "aside-note"), undefined);
  const see = async (cookie = key) => (await ask(dashboard.base, "/", { headers: { Cookie: `bf_aside=${cookie}` } })).body;

  let body = await see();
  assert.equal(headline(body), "1 thing is set aside");
  assert.deepEqual(testids(body, "look"), []);
  assert.equal(testid(body, "looked-at"), undefined);
  assert.doesNotMatch(body, /class="ov-calm"/, "no green check");
  assert.match(testid(body, "aside-note"), /may still need somebody/);
  handler.data.stats = failed(5);
  assert.equal(headline(await see()), "1 thing is set aside");
  handler.data.stats = failed(900);
  assert.deepEqual(testids(await see(), "look"), ["900 jobs failed or timed out in the last hour"]);

  handler.data.stats = failed(3);
  handler.data.asOf = "2026-12-22T11:00:00Z";
  handler.data.workers[0].last_heartbeat_at = "2026-12-22T10:59:59Z";
  assert.equal(headline(await see()), "1 thing needs you", "the next full hour");
  handler.data.asOf = "2026-12-22T10:20:00Z";
  handler.data.workers = [worker({ id: UUID(2), last_heartbeat_at: "2026-12-22T10:19:59Z" })];
  assert.equal(headline(await see()), "1 thing needs you", "another tenant has another first worker");
  assert.equal(headline(await see("f..abcde~junk")), "1 thing needs you", "a key of the old form");
});

test("an entry set aside is hidden in that browser only, is still counted, and comes back when the trouble is new", async () => {
  const quietSince = (seconds) => new Date(Date.now() - seconds * 1000).toISOString();
  handler.data.jobs = [];
  handler.data.workers = [
    worker({ id: UUID(1), name: "alpha", last_heartbeat_at: quietSince(300) }),
    worker({ id: UUID(2), name: "beta", last_heartbeat_at: quietSince(400) }),
  ];
  const post = (form, headers = {}) =>
    ask(dashboard.base, "/actions/aside", {
      method: "POST",
      headers: { Origin: dashboard.base, "Content-Type": "application/x-www-form-urlencoded", ...headers },
      body: new URLSearchParams(form).toString(),
    });
  let { body } = await dashboard.get("/");
  const [key] = [...body.matchAll(/name="key" value="([^"]+)"/g)].map(([, value]) => value);
  assert.match(body, /<form action="\/actions\/aside" method="post">/);

  const asked = api.state.requests.length;
  const made = await post({ key, ended: "24h", span: "6" });
  assert.equal(made.status, 303);
  assert.equal(made.headers.location, "/?ended=24h&span=6");
  const [cookie] = made.headers["set-cookie"];
  assert.match(cookie, /^bf_aside=[^;]+; Max-Age=\d+; Path=\/; HttpOnly; SameSite=Lax$/);
  assert.equal(api.state.requests.length, asked, "the API is told nothing");

  const see = async (sent) => (await ask(dashboard.base, "/", { headers: { Cookie: sent } })).body;
  body = await see(cookie.split(";")[0]);
  assert.equal(headline(body), "1 other thing needs you");
  assert.deepEqual(testids(body, "look"), ["beta has gone quiet"]);
  assert.equal(testid(body, "set-aside"), "Show 1 set aside");
  assert.equal(headline((await dashboard.get("/")).body), "2 things need you", "only in that browser");
  handler.data.workers[0].last_heartbeat_at = quietSince(200);
  assert.equal(headline(await see(cookie.split(";")[0])), "2 things need you", "it went quiet once more");

  const back = await post({ back: "all" });
  assert.equal(back.headers.location, "/");
  assert.match(back.headers["set-cookie"][0], /^bf_aside=; Max-Age=0;/);

  for (const [headers, status] of [
    [{ Origin: "https://evil.example" }, 403],
    [{ Origin: "null" }, 403],
    [{ "Sec-Fetch-Site": "cross-site" }, 403],
    [{ "Content-Type": "text/plain" }, 415],
  ]) {
    const refused = await post({ key }, headers);
    assert.equal(refused.status, status, JSON.stringify(headers));
    assert.equal(refused.headers["set-cookie"], undefined);
  }
  for (const form of [{}, { key: "junk" }, { key: `${key}; Domain=evil` }, { key, pad: "x".repeat(2000) }]) {
    assert.equal((await post(form)).status, 400);
  }
  assert.equal((await post({ key, span: "//evil.example", ended: "x" })).headers.location, "/");
  assert.equal((await ask(dashboard.base, "/actions/aside")).status, 405, "never by a link");
});

test("jobs no worker can run and a dead fleet need somebody, on every page a skip link and the pause button", async () => {
  handler.data.jobs = [];
  handler.data.workers = [worker({ id: UUID(1), status: "OFFLINE", active_jobs: 0, last_heartbeat_at: secondsAgo(600) })];
  let { body } = await dashboard.get("/");
  assert.equal(headline(body), "1 thing needs you");
  assert.deepEqual(testids(body, "look"), ["No worker is online"]);
  assert.match(body, /aria-label="Set aside: No worker is online"/);
  assert.match(body, /<a class="skip" href="#content">Skip to main content<\/a>/);
  assert.match(body, /<main id="content" tabindex="-1"/);
  assert.match(body, /<button[^>]*aria-label="Pause auto-refresh"[^>]*>Pause<\/button>/);
  assert.match(visibleText(body), /Refreshes every 5 s/);

  handler.data.workers = [worker({ id: UUID(1) })];
  handler.data.jobs = [job({ id: UUID(7), status: "QUEUED", scheduling_reason: "WORKFLOW_NOT_ADVERTISED" })];
  handler.data.stats = jobStats({ queued_by_reason: [{ reason: "WORKFLOW_NOT_ADVERTISED", count: 1001 }] });
  ({ body } = await dashboard.get("/"));
  assert(testids(body, "look").includes("No worker can run 1,001 queued jobs: none has their workflow"));

  handler.data.stats = null;
  handler.data.lacksStats = true;
  handler.data.jobs = jobs(9, () => ({ status: "QUEUED", scheduling_reason: "NO_COMPATIBLE_WORKER" }));
  ({ body } = await dashboard.get("/"));
  assert.deepEqual(testids(body, "look"), ["No worker can run at least 6 queued jobs: none fits what they ask for"]);
  assert.match(visibleText(body), /Only the 6 oldest queued jobs were read\./);
});
