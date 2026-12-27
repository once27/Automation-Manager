import assert from "node:assert/strict";
import test from "node:test";
import { API_KEY, JOB_STATES, envelope, job, jobStats, makeHandler, many, secondsAgo, startFakeApi, worker } from "./support/fake-api.mjs";
import { startDashboard } from "./support/dashboard.mjs";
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
  assert.equal(headline(body), "Overview", "it cannot say that nothing needs a look");
  assert.equal(testid(body, "problem-kind"), undefined);
  assert.equal(visibleText(body).split("This API version cannot count jobs. Upgrade the API.").length - 1, 1);
  assert.equal(testid(body, "workers-answer"), "1 of 1 worker answers.");
  assert.match(body, /still-here/);
  assert.match(body, new RegExp(`href="/jobs/${UUID(7)}"`));
  const noJobNumbers = () => {
    assert.doesNotMatch(body, /data-testid="(job-count|jobs-running|finished|reason|looked-at)/);
    assert.doesNotMatch(visibleText(body), /Nothing needs a look|waiting to retry|Finished in|Why they wait/);
  };
  noJobNumbers();
  handler.data.jobs = [];
  ({ body } = await dashboard.get("/"));
  assert.match(body, /No jobs are waiting for a worker\./);
  noJobNumbers();

  handler.data.workers = [];
  handler.data.jobs = [job({ id: UUID(7), status: "QUEUED" })];
  ({ body } = await dashboard.get("/"));
  assert.equal(headline(body), "At least 1 thing needs a look");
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
  assert.equal(headline(body), "At least 1 thing needs a look");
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

test("the overview makes exactly five calls", async () => {
  handler.data.workers = [];
  handler.data.jobs = [];
  await dashboard.get("/");
  api.state.requests.length = 0;
  await dashboard.get("/");
  // No `order` on the jobs call: the oldest queued job needs the API's default, oldest first.
  assert.deepEqual(api.state.requests.map(({ path, search }) => path + search).sort(), [
    "/api/v1/jobs/stats",
    "/api/v1/jobs?status=FAILED&limit=5&order=newest",
    "/api/v1/jobs?status=QUEUED&limit=1",
    "/api/v1/jobs?status=TIMED_OUT&limit=5&order=newest",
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
  assert.equal(headline(body), "3 things need a look");
  assert.deepEqual(testids(body, "look"), [
    "quiet-one has gone quiet",
    "broken-one reports an error",
    "16 jobs failed or timed out in the last hour",
  ]);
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
  assert.equal(headline(body), "Nothing needs a look");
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
  assert.equal(headline(body), "Nothing needs a look");
  assert.deepEqual(testids(body, "fleet-status").sort(), ["Draining", "Online"]);
  assert.doesNotMatch(body, /class="win quiet"/);

  handler.data.workers = [worker({ id: UUID(1) }), draining(2, 0), draining(3, 2)];
  ({ body } = await dashboard.get("/"));
  assert.equal(headline(body), "1 thing needs a look");
  assert.deepEqual(testids(body, "look"), ["drain-3 is draining and has gone quiet"]);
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
  assert.equal(headline(body), "Nothing needs a look");
  assert.deepEqual(testids(body, "look"), []);
  assert.doesNotMatch(body, /class="[^"]*\b(?:border-bad|border-warn|bg-bad-bg|bg-warn-bg)\b[^"]*"[^>]*>Offline</);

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
  assert.equal(headline(body), "Nothing needs a look");
  assert.equal(testid(body, "workers-answer"), "1 of 1 worker answers.");
  handler.data.workers = [worker({ id: UUID(1), last_heartbeat_at: secondsAgo(840) })];
  ({ body } = await dashboard.get("/"));
  assert.equal(headline(body), "1 thing needs a look");
  assert.match(visibleText(body), /last heard from 4 min ago/);

  handler.data.lacksStats = true;
  ({ body } = await dashboard.get("/"));
  assert.equal(headline(body), "At least 1 thing needs a look", "this machine's clock stands in");
  handler.data.workers = [worker({ id: UUID(1) })];
  ({ body } = await dashboard.get("/"));
  assert.equal(headline(body), "Overview");
});

test("many quiet workers are counted, not all named, and a worker's name is only text", async () => {
  handler.data.jobs = [];
  handler.data.workers = many(8, ({ id, index }) => worker({ id, name: `<b>w${index}</b>`, last_heartbeat_at: secondsAgo(240) }));
  const { body } = await dashboard.get("/");
  assert.equal(headline(body), "8 things need a look");
  assert.equal(testids(body, "look").length, 5);
  assert.equal(testid(body, "looks-more"), "and 3 more workers");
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
  assert.match(body, /No job here has failed or timed out\./);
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
  assert.deepEqual(testids(body, "fleet-status"), ["Quiet", "Online", "Other / unknown"]);
  assert.equal((cards[0].split("</article>")[0].match(/class="slot( busy)?"/g) ?? []).length, 2);
  assert.match(cards[1], /fine/);
  assert.match(visibleText(`<a ${cards[1].split("</article>")[0]}`), /3 of 2147483647 jobs/);
  assert.equal((cards[1].split("</article>")[0].match(/class="slot( busy)?"/g) ?? []).length, 0, "too many to draw");
  assert.equal(body.includes("BRAND_NEW_STATUS"), false);
  assert.match(body, new RegExp(`href="/workers/${UUID(1)}"`));
  assert.doesNotMatch(body, /href="\/workers\/not-a-uuid"/);
});

test("the fleet draws at most 24 cards and says how many are left out", async () => {
  handler.data.jobs = [];
  handler.data.workers = many(30, ({ id, index }) => worker({ id, name: `w${index}` }));
  let { body } = await dashboard.get("/");
  assert.equal(body.split('data-testid="fleet-card"').length - 1, 24);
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
