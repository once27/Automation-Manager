import assert from "node:assert/strict";
import test from "node:test";
import { API_KEY, POOL_ID, envelope, makeHandler, many, pool, startFakeApi, worker } from "./support/fake-api.mjs";
import { startDashboard } from "./support/dashboard.mjs";
import { h1Count, testid, testids, titleOf, visibleText } from "./support/html.mjs";

const OTHER_POOL = "abcdefab-7777-4777-8777-777777777778";
const POOLS_PATH = "/api/v1/worker-pools";
const WORKERS_PATH = "/api/v1/workers";

const handler = makeHandler();
let failing = [];
let api;
let dashboard;

test.before(async () => {
  api = await startFakeApi((url, request) => {
    if (failing.includes(url.pathname)) return envelope(500, "INTERNAL_ERROR", "req-500");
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
  failing = [];
  handler.data.pools = [pool()];
  handler.data.workers = [worker({ pool_id: POOL_ID })];
});

test("the pools list shows each pool and asks for pools and workers once", { timeout: 90_000 }, async () => {
  const before = api.state.requests.length;
  const { status, body } = await dashboard.get("/pools");
  assert.equal(status, 200);
  assert.deepEqual(
    api.state.requests.slice(before).map((request) => request.path + request.search).sort(),
    [`${POOLS_PATH}?limit=1000`, `${WORKERS_PATH}?limit=1000`],
  );
  assert.match(visibleText(body), /Pools \(1\)/);
  assert.equal(h1Count(body), 1);
  assert.equal(titleOf(body), "Pools | BrowserFleet");
  assert.match(body, /<caption>Pools<\/caption>/);
  assert.match(body, /<th scope="col">Active \/ max jobs<\/th>/);
  assert.equal(testid(body, "pool-name"), "pool-one");
  assert.equal(testid(body, "pool-description"), "General work");
  assert.deepEqual(testids(body, "pool-label"), ["tier=standard"]);
  assert.equal(testid(body, "pool-workers"), "1");
  assert.equal(testid(body, "pool-running"), "1 / 4");
  assert.match(visibleText(body), /2026-12-15 09:00:00 UTC/);
  assert.equal(testid(body, "problem-kind"), undefined);
  assert.equal(testid(body, "outside-pools"), undefined);
  assert.deepEqual(body.match(/href="\/pools\/[^"]*"/g), [`href="/pools/${POOL_ID}"`], "a link to the pool, and none to a new one");
});

test("workers and running jobs are summed per pool, whatever the worker's status and the id's case", async () => {
  handler.data.pools = [pool(), pool({ id: OTHER_POOL, name: "pool-two", max_concurrency: 9 })];
  handler.data.workers = [
    worker({ id: "a", pool_id: POOL_ID, active_jobs: 2 }),
    worker({ id: "b", pool_id: POOL_ID, active_jobs: 1, status: "OFFLINE" }),
    worker({ id: "c", pool_id: OTHER_POOL.toUpperCase(), active_jobs: 5, status: "DISABLED" }),
    worker({ id: "d", pool_id: null, active_jobs: 7 }),
  ];
  const { body } = await dashboard.get("/pools");
  assert.deepEqual(testids(body, "pool-workers"), ["2", "1"]);
  assert.deepEqual(testids(body, "pool-running"), ["3 / 4", "5 / 9"]);
  assert.match(testid(body, "outside-pools"), /^1 worker is in no pool/);
});

test("one unknown count makes that pool's running figure unknown, not lower", async () => {
  handler.data.pools = [pool(), pool({ id: OTHER_POOL, max_concurrency: null })];
  handler.data.workers = [
    worker({ id: "a", pool_id: POOL_ID, active_jobs: null }),
    worker({ id: "b", pool_id: POOL_ID, active_jobs: 2 }),
    worker({ id: "c", pool_id: OTHER_POOL, active_jobs: 0 }),
  ];
  const { body } = await dashboard.get("/pools");
  assert.deepEqual(testids(body, "pool-workers"), ["2", "1"]);
  assert.deepEqual(testids(body, "pool-running"), ["— / 4", "0 / —"]);
});

test("figures from a full page of 1000 workers are lower bounds", async () => {
  const EMPTY_POOL = "abcdefab-7777-4777-8777-777777777779";
  const UNKNOWN_POOL = "abcdefab-7777-4777-8777-777777777770";
  const poolOf = (index) => (index < 300 ? POOL_ID : index < 900 ? OTHER_POOL : index === 900 ? UNKNOWN_POOL : null);
  handler.data.pools = [POOL_ID, OTHER_POOL, EMPTY_POOL, UNKNOWN_POOL].map((id) => pool({ id }));
  handler.data.workers = many(1000, ({ id, index }) =>
    worker({ id, pool_id: poolOf(index), active_jobs: index === 900 ? null : 1 }),
  );
  let { body } = await dashboard.get("/pools");
  assert.deepEqual(testids(body, "pool-workers"), ["300+", "600+", "0+", "1+"]);
  assert.deepEqual(testids(body, "pool-running"), ["300+ / 4", "600+ / 4", "0+ / 4", "— / 4"]);
  assert.match(testid(body, "outside-pools"), /^99\+ workers are in no pool/);

  handler.data.workers.pop();
  ({ body } = await dashboard.get("/pools"));
  assert.deepEqual(testids(body, "pool-workers"), ["300", "600", "0", "1"]);
  assert.match(testid(body, "outside-pools"), /^98 workers are in no pool/);
});

test("a full page of pools says there may be more", async () => {
  handler.data.pools = many(1000, ({ id }) => pool({ id }));
  const { body } = await dashboard.get("/pools");
  assert.match(visibleText(body), /Pools \(1000\+\)/);
});

test("when the workers cannot be read, the pools still show, without the two figures", async () => {
  failing = [WORKERS_PATH];
  const { status, body } = await dashboard.get("/pools");
  assert.equal(status, 200);
  assert.equal(testid(body, "problem-kind"), "server");
  assert.equal(testid(body, "pool-name"), "pool-one");
  assert.equal(testid(body, "pool-workers"), "—");
  assert.equal(testid(body, "pool-running"), "— / 4");
  assert.equal(testid(body, "outside-pools"), undefined);
  assert.equal(h1Count(body), 1);
});

test("when the pools cannot be read, one problem shows and the heading and navigation stay", async () => {
  for (const paths of [[POOLS_PATH], [POOLS_PATH, WORKERS_PATH]]) {
    failing = paths;
    const { status, body } = await dashboard.get("/pools");
    assert.equal(status, 200);
    assert.deepEqual(testids(body, "problem-kind"), ["server"]);
    assert.equal(h1Count(body), 1);
    assert.match(body, /<h1[^>]*>Pools<\/h1>/);
    assert.match(body, /<nav[^>]*aria-label="Main"/);
    assert.doesNotMatch(body, /<table/);
    assert.doesNotMatch(body, /No pools/);
  }
});

test("an empty pool list says so, and still mentions workers outside any pool", async () => {
  handler.data.pools = [];
  handler.data.workers = [worker({ id: "a" }), worker({ id: "b" })];
  const { body } = await dashboard.get("/pools");
  assert.match(visibleText(body), /Pools \(0\)/);
  assert.match(body, /No pools exist\./);
  assert.match(testid(body, "outside-pools"), /^2 workers are in no pool/);
});

test("a worker in a pool that is not listed is not called poolless", async () => {
  handler.data.workers = [worker({ pool_id: OTHER_POOL })];
  const { body } = await dashboard.get("/pools");
  assert.equal(testid(body, "pool-workers"), "0");
  assert.equal(testid(body, "outside-pools"), undefined);
});

test("odd labels and null fields render as plain text and placeholders", async () => {
  handler.data.pools = [
    pool({ name: null, description: null, labels: { a: null, b: { x: 1 }, c: [1], d: 3, e: true, f: "", constructor: "g" }, max_concurrency: { x: 1 }, created_at: null }),
    pool({ id: OTHER_POOL, name: "  ", labels: {} }),
    pool({ id: "not-a-uuid", labels: "odd" }),
  ];
  const { status, body } = await dashboard.get("/pools");
  assert.equal(status, 200);
  assert.deepEqual(testids(body, "pool-name"), [POOL_ID, OTHER_POOL, "pool-one"]);
  assert.equal(testids(body, "pool-description")[0], "—");
  assert.deepEqual(testids(body, "pool-label"), ["a=—", "b=—", "c=—", "d=3", "e=true", "f=—", "constructor=g"]);
  assert.equal(testids(body, "pool-running")[0], "1 / —");
  assert.equal((body.match(/data-testid="pool-no-labels"/g) ?? []).length, 2);
  const text = visibleText(body);
  assert.doesNotMatch(text, /\bnull\b/);
  assert.doesNotMatch(text, /\[object Object\]/);
});

test("HTML in a pool's name, description or labels is escaped", async () => {
  const hostile = '"><img src=x onerror=alert(1)>';
  handler.data.pools = [pool({ name: hostile, description: hostile, labels: { [hostile]: hostile } })];
  const { body } = await dashboard.get("/pools");
  const markup = body.replace(/<script[\s\S]*?<\/script>/g, "");
  assert.equal(markup.includes("<img"), false);
  assert.match(testid(markup, "pool-label"), /&lt;img.*=.*&lt;img/);
  assert.doesNotMatch(markup, /(class|style|href)="[^"]*onerror/);
});

test("only authenticated GET requests were sent", () => {
  assert(api.state.requests.length > 0, "the assertion below would be vacuous without requests");
  assert.deepEqual(api.state.violations, []);
});
