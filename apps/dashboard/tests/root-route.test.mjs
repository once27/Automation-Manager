import assert from "node:assert/strict";
import test from "node:test";
import { API_KEY, JOB_STATES, job, makeHandler, many, secondsAgo, startFakeApi, worker } from "./support/fake-api.mjs";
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

test("a full page of jobs is shown as 1000+, 999 is exact", async () => {
  handler.data.jobs = jobs(1000, () => ({ status: "QUEUED" }));
  let { body } = await dashboard.get("/");
  assert.equal(testid(body, "job-count-QUEUED"), "1000+");
  assert.equal(testid(body, "job-count-TOTAL"), "1000+");
  handler.data.jobs = jobs(999, () => ({ status: "QUEUED" }));
  ({ body } = await dashboard.get("/"));
  assert.equal(testid(body, "job-count-QUEUED"), "999");
  assert.equal(testid(body, "job-count-TOTAL"), "999");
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

test("the overview asks the API only for limits it allows", async () => {
  await dashboard.get("/");
  const recent = api.state.requests.slice(-11);
  assert.equal(recent.length, 11, "one workers call, nine state calls and one unfiltered jobs call");
  for (const request of recent) assert.match(request.search, /limit=1000/);
  const jobCalls = recent.filter((request) => request.path === "/api/v1/jobs");
  assert.equal(jobCalls.length, 10);
  assert.equal(jobCalls.filter((request) => !request.search.includes("status=")).length, 1, "exactly one unfiltered call");
  for (const request of recent) {
    assert.doesNotMatch(request.search, /order=/, "the oldest queued job needs the API's default order, oldest first");
  }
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
  const { body } = await dashboard.get("/");
  assert.equal(testid(body, "job-count-QUEUED"), "1");
  assert.equal(testid(body, "job-count-OTHER"), "3", "unknown and null statuses are counted, not dropped");
  assert.equal(testid(body, "job-count-TOTAL"), "4");
  assert.equal(body.includes("BRAND_NEW_STATE"), false, "the unknown status text is not echoed");
  assert.doesNotMatch(visibleText(body), /oldest 1000/, "no sampling note while every job was seen");
});

test("with 1000 or more jobs other and total are lower bounds and the page says which jobs were seen", async () => {
  handler.data.workers = [];
  handler.data.jobs = jobs(1200, (index) => ({ status: index < 7 ? "BRAND_NEW_STATE" : index < 600 ? "QUEUED" : "FAILED" }));
  const { body } = await dashboard.get("/");
  assert.equal(testid(body, "job-count-OTHER"), "7+");
  assert.equal(testid(body, "job-count-QUEUED"), "593");
  assert.equal(testid(body, "job-count-FAILED"), "600");
  assert.equal(testid(body, "job-count-TOTAL"), "1200+");
  assert.match(visibleText(body), /oldest 1000 jobs/);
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

test("the oldest queued job and the waiting reasons come from the queued list", async () => {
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

test("waiting reason counts over a full queued list are lower bounds", async () => {
  handler.data.workers = [];
  handler.data.jobs = jobs(1000, () => ({ status: "QUEUED" }));
  const { body } = await dashboard.get("/");
  assert.deepEqual(testids(body, "reason-count"), ["1000+"]);
  assert.match(visibleText(body), /oldest 1000 queued jobs/);
});
