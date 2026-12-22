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
  assert.equal(testid(body, "job-count-QUEUED"), "1200");
  assert.equal(testid(body, "job-count-FAILED"), "1300");
  assert.equal(testid(body, "job-count-OTHER"), "0");
  assert.equal(testid(body, "job-count-TOTAL"), "2500");
  assert.equal(headline(body), "0 browsers in the air, 1200 jobs waiting");
  assert.doesNotMatch(visibleText(body), /oldest 1000|at least|\d\+/);

  handler.data.stats = jobStats();
  ({ body } = await dashboard.get("/"));
  assert.deepEqual(jobFigures(body), {
    QUEUED: "2032",
    DISPATCHED: "0",
    RUNNING: "113",
    CANCEL_REQUESTED: "0",
    RETRY_PENDING: "125",
    SUCCEEDED: "168039",
    FAILED: "17939",
    CANCELLED: "5844",
    TIMED_OUT: "5908",
    OTHER: "1",
    TOTAL: "200001",
  });
  assert.equal(headline(body), "113 browsers in the air, 2032 jobs waiting");
});

const OUTCOMES = ["succeeded", "failed", "timed_out", "cancelled"];
/** The figures of one throughput window: the main number, then each outcome. */
const windowFigures = (body, seconds) => ["total", ...OUTCOMES].map((name) => testid(body, `ended-${seconds}-${name}`));

test("the throughput card shows both windows, each outcome, and cancelled jobs apart from the main number", async () => {
  handler.data.workers = [];
  handler.data.stats = jobStats();
  let { body } = await dashboard.get("/");
  assert.deepEqual(windowFigures(body, 3600), ["136", "120", "12", "4", "4"]);
  assert.deepEqual(windowFigures(body, 86400), ["3200", "2800", "300", "100", "100"]);
  const text = visibleText(body);
  assert.match(text, /Last hour 136 jobs ended, not cancelled 120 succeeded 12 failed 4 timed out 4 cancelled, not included/);
  assert.match(text, /Last 24 hours 3200 jobs ended, not cancelled/);
  assert.match(text, /succeeded, failed or timed out\. Cancelled jobs are not included/);

  handler.data.stats = null;
  handler.data.jobs = [
    job({ id: "j1", status: "SUCCEEDED", updated_at: secondsAgo(60) }),
    job({ id: "j2", status: "FAILED", updated_at: secondsAgo(7200) }),
    job({ id: "j3", status: "CANCELLED", updated_at: secondsAgo(60) }),
    job({ id: "j4", status: "RUNNING", updated_at: secondsAgo(60) }),
  ];
  ({ body } = await dashboard.get("/"));
  assert.deepEqual(windowFigures(body, 3600), ["1", "1", "0", "0", "1"]);
  assert.deepEqual(windowFigures(body, 86400), ["2", "1", "1", "0", "1"]);
  assert.match(visibleText(body), /Last hour 1 job ended, not cancelled/);

  handler.data.jobs = [];
  ({ body } = await dashboard.get("/"));
  for (const seconds of [3600, 86400]) assert.deepEqual(windowFigures(body, seconds), ["0", "0", "0", "0", "0"]);
});

test("with an API that cannot count jobs the page says so, and shows the fleet and the oldest queued job but no job number", async () => {
  handler.data.workers = [worker({ id: UUID(1), name: "still-here" })];
  handler.data.jobs = [job({ id: UUID(7), status: "QUEUED", created_at: secondsAgo(1), scheduling_reason: "NO_FREE_CAPACITY" })];
  handler.data.lacksStats = true;
  let { status, body } = await dashboard.get("/");
  assert.equal(status, 200);
  assert.equal(h1Count(body), 1);
  assert.doesNotMatch(headline(body), /\d/);
  assert.equal(testid(body, "problem-kind"), undefined);
  assert.equal(visibleText(body).split("This API version cannot count jobs. Upgrade the API.").length - 1, 1);
  assert.equal(testid(body, "workers-online"), "1 of 1 workers online.");
  assert.match(body, /still-here/);
  assert.match(body, new RegExp(`href="/jobs/${UUID(7)}"`));
  const noJobNumbers = () => {
    assert.doesNotMatch(body, /data-testid="(job-count|ended|reason)-/);
    assert.doesNotMatch(visibleText(body), /in the air|Job pipeline|Throughput|Why jobs are waiting|Nothing is queued/);
  };
  noJobNumbers();
  handler.data.jobs = [];
  ({ body } = await dashboard.get("/"));
  assert.match(body, /No jobs waiting/);
  noJobNumbers();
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

test("the overview makes exactly three calls", async () => {
  handler.data.workers = [];
  handler.data.jobs = [];
  await dashboard.get("/");
  api.state.requests.length = 0;
  await dashboard.get("/");
  // No `order` on the jobs call: the oldest queued job needs the API's default, oldest first.
  assert.deepEqual(api.state.requests.map(({ path, search }) => path + search).sort(), [
    "/api/v1/jobs/stats",
    "/api/v1/jobs?status=QUEUED&limit=1",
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
  assert.equal(testid(body, "job-count-TOTAL"), "200008");
  assert.deepEqual(testids(body, "reason-label"), ["Other reason"]);
  assert.deepEqual(testids(body, "reason-count"), ["2032"]);
  for (const rsc of [false, true]) {
    assert.doesNotMatch((await dashboard.get("/", { rsc })).body, /BRAND_NEW|OTHER_NEW/, `unknown text is not sent, rsc=${rsc}`);
  }
});

const UUID = (n) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const headline = (body) => visibleText(/<h1[^>]*>([\s\S]*?)<\/h1>/.exec(body)[1]).trim().replace(/\s+,/g, ",");

test("the headline counts running and queued jobs, online workers and silent ones", async () => {
  handler.data.workers = [
    worker({ id: "w1", status: "ONLINE" }),
    worker({ id: "w2", status: "BUSY", last_heartbeat_at: secondsAgo(240) }),
    worker({ id: "w3", status: "DRAINING" }),
    worker({ id: "w4", status: "OFFLINE", last_heartbeat_at: secondsAgo(7200) }),
  ];
  handler.data.jobs = [job({ id: "j1", status: "RUNNING" }), job({ id: "j2", status: "QUEUED" })];
  const { body } = await dashboard.get("/");
  assert.equal(headline(body), "1 browser in the air, 1 job waiting");
  assert.equal(testid(body, "workers-online"), "2 of 4 workers online.");
  assert.equal(testid(body, "workers-silent"), "1 has gone quiet and needs a look.");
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
  assert.match(cards[0], /silent, last seen 4 min ago/);
  assert.equal((cards[0].split("</article>")[0].match(/class="slot( busy)?"/g) ?? []).length, 2);
  assert.match(cards[1], /fine/);
  assert.match(visibleText(`<a ${cards[1].split("</article>")[0]}`), /3 of 2147483647 slots/);
  assert.equal((cards[1].split("</article>")[0].match(/class="slot( busy)?"/g) ?? []).length, 0, "too many to draw");
  assert.match(cards[2], /Other \/ unknown/);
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
    job({ id: UUID(7), status: "QUEUED", created_at: secondsAgo(1), scheduling_reason: "NO_FREE_CAPACITY" }),
    job({ id: UUID(8), status: "QUEUED", scheduling_reason: "NO_FREE_CAPACITY" }),
    job({ id: UUID(9), status: "QUEUED", scheduling_reason: "<b>BRAND_NEW_REASON</b>" }),
  ];
  let { body } = await dashboard.get("/");
  assert.match(body, new RegExp(`href="/jobs/${UUID(7)}"`));
  assert.deepEqual(testids(body, "reason-label"), ["No free capacity", "Other reason"]);
  assert.deepEqual(testids(body, "reason-count"), ["2", "1"]);
  assert.equal(body.includes("BRAND_NEW_REASON"), false);
  handler.data.jobs = [];
  ({ body } = await dashboard.get("/"));
  assert.match(body, /No jobs waiting/);
  assert.deepEqual(testids(body, "reason-label"), []);
});

test("waiting reason counts above 1000 are exact and add up to the queued jobs", async () => {
  handler.data.workers = [];
  handler.data.jobs = jobs(2500, (index) => ({ status: "QUEUED", scheduling_reason: index < 1400 ? "NO_FREE_CAPACITY" : null }));
  const { body } = await dashboard.get("/");
  assert.deepEqual(testids(body, "reason-label"), ["No free capacity", "Not checked yet"]);
  assert.deepEqual(testids(body, "reason-count"), ["1400", "1100"]);
  assert.equal(testid(body, "job-count-QUEUED"), "2500");
  assert.doesNotMatch(visibleText(body), /oldest 1000/);
});
