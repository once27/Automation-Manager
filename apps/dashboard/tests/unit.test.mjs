// Pure modules, loaded straight from the TypeScript sources (Node strips the types). They must not import
// each other at runtime, which is also why these tests need no Next.js server and run in about a second.
import assert from "node:assert/strict";
import test from "node:test";
import {
  PLACEHOLDER,
  attemptError,
  countByStatus,
  countLabel,
  heartbeat,
  isMissing,
  json,
  label,
  overviewJobTotals,
  pageSlice,
  ratio,
  relative,
  secondsSince,
  show,
} from "../app/lib/format.ts";
import {
  parseAttemptPage,
  parseEventPage,
  parseJob,
  parseJobPage,
  parseWorker,
  parseWorkerPage,
} from "../app/lib/guards.ts";
import { REFRESH_INTERVAL_MS, createRefresher, startAutoRefresh } from "../app/lib/refresh-logic.ts";
import { JOB_STATES, WORKER_STATUSES } from "../app/lib/types.ts";

const NOW = Date.parse("2026-12-15T12:00:00Z");
const ago = (seconds) => new Date(NOW - seconds * 1000).toISOString();

test("show never renders null, undefined or the word null", () => {
  assert.equal(show(null), PLACEHOLDER);
  assert.equal(show(undefined), PLACEHOLDER);
  assert.equal(show(""), PLACEHOLDER);
  assert.equal(show(0), "0");
  assert.equal(show("x"), "x");
  assert.equal(ratio(null, 3), `${PLACEHOLDER} / 3`);
  assert.equal(ratio(1, 3), "1 / 3");
});

test("the stale boundary is strictly above 60 seconds", () => {
  assert.equal(heartbeat(ago(59), NOW).stale, false);
  assert.equal(heartbeat(ago(60), NOW).stale, false);
  assert.equal(heartbeat(ago(61), NOW).stale, true);
});

test("a never-heartbeated worker says never once and is not called stale", () => {
  for (const value of [null, undefined]) {
    const beat = heartbeat(value, NOW);
    assert.equal(beat.text, "never");
    assert.equal(beat.stale, false);
  }
});

test("an unparsable heartbeat says invalid date and is stale, never 'never'", () => {
  for (const value of ["garbage", "123", 1234, {}, "2026-13-45T99:00:00Z"]) {
    const beat = heartbeat(value, NOW);
    assert.equal(beat.text, "invalid date", String(value));
    assert.equal(beat.stale, true);
  }
  assert.equal(secondsSince("not a date", NOW), null);
});

test("a valid heartbeat shows the age and the stale flag", () => {
  assert.deepEqual(
    { text: heartbeat(ago(10), NOW).text, stale: heartbeat(ago(10), NOW).stale },
    { text: "10 s ago", stale: false },
  );
  assert.equal(heartbeat(ago(120), NOW).stale, true);
  assert.equal(relative(125), "2 min ago");
  // A timestamp in the future is clamped to 0 s rather than going negative.
  assert.equal(secondsSince(new Date(NOW + 5000).toISOString(), NOW), 0);
});

test("countLabel marks a full page as at least the limit", () => {
  assert.equal(countLabel(999, 1000), "999");
  assert.equal(countLabel(1000, 1000), "1000+");
});

test("pageSlice detects a real next page from limit + 1 rows", () => {
  const rows = (n) => Array.from({ length: n }, (_, index) => index);
  assert.deepEqual([pageSlice(rows(49), 50).shown.length, pageSlice(rows(49), 50).hasMore], [49, false]);
  assert.deepEqual([pageSlice(rows(50), 50).shown.length, pageSlice(rows(50), 50).hasMore], [50, false]);
  assert.deepEqual([pageSlice(rows(51), 50).shown.length, pageSlice(rows(51), 50).hasMore], [50, true]);
});

test("countByStatus puts unknown, null and non-string statuses in other", () => {
  const items = [
    { status: "ONLINE" },
    { status: "ONLINE" },
    { status: "BUSY" },
    { status: "NEW_STATUS" },
    { status: null },
  ];
  const { counts, other } = countByStatus(items, WORKER_STATUSES);
  assert.equal(counts.ONLINE, 2);
  assert.equal(counts.BUSY, 1);
  assert.equal(counts.ERROR, 0);
  assert.equal(other, 2);
});

test("json never throws on values it cannot serialise", () => {
  const circular = {};
  circular.self = circular;
  assert.equal(typeof json(circular), "string");
  let deep = {};
  for (let index = 0; index < 100_000; index += 1) deep = { deep };
  assert.equal(typeof json(deep), "string");
  assert.equal(json({ a: 1 }), '{\n  "a": 1\n}');
});

const jobRaw = (overrides = {}) => ({
  id: "j1",
  workflow_name: "wf",
  workflow_version: "1.0.0",
  status: "RUNNING",
  attempt_count: 1,
  max_attempts: 3,
  created_at: "2026-12-15T10:00:00Z",
  updated_at: "2026-12-15T10:00:05Z",
  version: 4,
  input: { secret: "SECRET" },
  result: { secret: "SECRET" },
  execution: { secret: "SECRET" },
  requirements: { secret: "SECRET" },
  ...overrides,
});

test("parseJob keeps only the displayed fields", () => {
  const job = parseJob(jobRaw());
  assert(job);
  assert.deepEqual(Object.keys(job).sort(), [
    "attempt_count",
    "created_at",
    "id",
    "max_attempts",
    "status",
    "updated_at",
    "version",
    "workflow_name",
    "workflow_version",
  ]);
  assert.equal(JSON.stringify(job).includes("SECRET"), false);
});

test("parseJob coerces surprising values and never lets an object through", () => {
  const job = parseJob(
    jobRaw({ version: { evil: 1 }, workflow_name: ["a"], attempt_count: null, status: 7, max_attempts: "3" }),
  );
  assert(job);
  assert.equal(job.version, null);
  assert.equal(job.workflow_name, null);
  assert.equal(job.attempt_count, null);
  assert.equal(job.status, "7");
  assert.equal(job.max_attempts, null);
  for (const value of Object.values(job)) assert(value === null || typeof value !== "object", "only null or scalars");
});

test("parse functions reject a response they cannot key or iterate", () => {
  assert.equal(parseJob(jobRaw({ id: undefined })), undefined);
  assert.equal(parseJob(jobRaw({ id: 5 })), undefined);
  assert.equal(parseJob(null), undefined);
  assert.equal(parseJob([]), undefined);
  assert.equal(parseJobPage({ items: "wrong" }), undefined);
  assert.equal(parseJobPage({ items: [null] }), undefined);
  assert.equal(parseJobPage({ items: [jobRaw(), { id: 3 }] }), undefined);
  assert.equal(parseJobPage({ items: [jobRaw()] })?.items.length, 1);
  assert.equal(parseWorkerPage({ items: [] })?.items.length, 0);
});

test("parseWorker, attempts and events coerce too", () => {
  const worker = parseWorker({
    id: "w1",
    name: { x: 1 },
    status: "WEIRD",
    platform: null,
    max_concurrency: "2",
    active_jobs: 1,
    last_heartbeat_at: 12,
    capabilities: "not an object",
    resource_capacity: null,
    resource_usage: { cpu: 1 },
  });
  assert(worker);
  assert.equal(worker.name, null);
  assert.equal(worker.status, "WEIRD");
  assert.equal(worker.max_concurrency, null);
  assert.deepEqual(worker.capabilities, {});
  assert.deepEqual(worker.resource_usage, { cpu: 1 });

  const attempts = parseAttemptPage({
    items: [{ id: "a1", attempt_number: 1, worker_id: { x: 1 }, status: "RUNNING", started_at: null, outcome_unknown: "yes" }],
  });
  assert(attempts);
  assert.equal(attempts.items[0].worker_id, null);
  assert.equal(attempts.items[0].outcome_unknown, false);

  const events = parseEventPage({ items: [{ id: "e1", event_type: "t", source: null, payload: [1], created_at: "x" }] });
  assert(events);
  assert.deepEqual(events.items[0].payload, {});
  assert.equal(events.items[0].source, null);
});

test("state lists match the API", () => {
  assert.equal(JOB_STATES.length, 9);
  assert.equal(WORKER_STATUSES.length, 7);
});

function fakeRefresher({ visibility = "visible", pending = false } = {}) {
  const state = { visibility, pending, refreshes: 0 };
  const refresher = createRefresher({
    visibility: () => state.visibility,
    pending: () => state.pending,
    refresh: () => {
      state.refreshes += 1;
    },
  });
  return { state, refresher };
}

test("a tick refreshes only a visible tab with no refresh pending", () => {
  const visible = fakeRefresher();
  visible.refresher.onTick();
  assert.equal(visible.state.refreshes, 1);

  const hidden = fakeRefresher({ visibility: "hidden" });
  hidden.refresher.onTick();
  assert.equal(hidden.state.refreshes, 0);

  const busy = fakeRefresher({ pending: true });
  busy.refresher.onTick();
  busy.refresher.onTick();
  assert.equal(busy.state.refreshes, 0, "a pending refresh is not stacked on");
  busy.state.pending = false;
  busy.refresher.onTick();
  assert.equal(busy.state.refreshes, 1);
});

test("becoming visible refreshes at once, becoming hidden does not", () => {
  const { state, refresher } = fakeRefresher({ visibility: "hidden" });
  refresher.onVisibilityChange();
  assert.equal(state.refreshes, 0);
  state.visibility = "visible";
  refresher.onVisibilityChange();
  assert.equal(state.refreshes, 1);
  state.pending = true;
  refresher.onVisibilityChange();
  assert.equal(state.refreshes, 1);
});

test("isMissing is true for null, undefined, empty and blank text only", () => {
  for (const value of [null, undefined, "", " ", "\t\n"]) assert.equal(isMissing(value), true, JSON.stringify(value));
  for (const value of [0, "0", "x", " x "]) assert.equal(isMissing(value), false, JSON.stringify(value));
});

test("label falls back to the id for a blank, whitespace-only or non-text name", () => {
  assert.equal(label("worker-one", "id-1"), "worker-one");
  assert.equal(label("  padded  ", "id-1"), "padded");
  for (const name of [null, undefined, "", "   ", "\t"]) assert.equal(label(name, "id-1"), "id-1", JSON.stringify(name));
});

test("attemptError shows the code, then the message only when there is one", () => {
  assert.equal(attemptError("E", "boom"), "E: boom");
  assert.equal(attemptError("E", null), "E");
  assert.equal(attemptError("E", ""), "E");
  assert.equal(attemptError("E", "   "), "E");
  assert.equal(attemptError(null, "orphan message"), "");
  assert.equal(attemptError("", null), "");
});

test("overviewJobTotals is exact when the unfiltered sample is not full", () => {
  const sample = [{ status: "QUEUED" }, { status: "BRAND_NEW" }, { status: null }];
  assert.deepEqual(overviewJobTotals(sample, JOB_STATES, [1, ...JOB_STATES.slice(1).map(() => 0)], 1000), {
    other: "2",
    total: "3",
  });
});

test("overviewJobTotals marks other and total as lower bounds when the sample is full", () => {
  const sample = Array.from({ length: 1000 }, (_, index) => ({ status: index < 5 ? "BRAND_NEW" : "QUEUED" }));
  const known = JOB_STATES.map((state) => (state === "QUEUED" ? 995 : state === "FAILED" ? 400 : 0));
  assert.deepEqual(overviewJobTotals(sample, JOB_STATES, known, 1000), { other: "5+", total: "1400+" });
  const small = [...known].map((count) => Math.min(count, 10));
  assert.deepEqual(overviewJobTotals(sample, JOB_STATES, small, 1000), { other: "5+", total: "1000+" });
});

function fakeEnvironment(overrides = {}) {
  const log = { intervals: [], cleared: [], added: [], removed: [], refreshes: 0 };
  const environment = {
    visibility: () => "visible",
    pending: () => false,
    refresh: () => {
      log.refreshes += 1;
    },
    setInterval: (callback, ms) => {
      log.intervals.push({ callback, ms });
      return `handle-${log.intervals.length}`;
    },
    clearInterval: (handle) => log.cleared.push(handle),
    addVisibilityListener: (callback) => log.added.push(callback),
    removeVisibilityListener: (callback) => log.removed.push(callback),
    ...overrides,
  };
  return { environment, log };
}

test("startAutoRefresh starts one 5 s interval and one visibility listener, and refreshes on both", () => {
  const { environment, log } = fakeEnvironment();
  startAutoRefresh(environment);
  assert.equal(log.intervals.length, 1);
  assert.equal(log.intervals[0].ms, REFRESH_INTERVAL_MS);
  assert.equal(log.added.length, 1);
  log.intervals[0].callback();
  log.added[0]();
  assert.equal(log.refreshes, 2);
});

test("the stop function clears the interval and removes the same listener it added", () => {
  const { environment, log } = fakeEnvironment();
  const stop = startAutoRefresh(environment);
  assert.equal(log.cleared.length + log.removed.length, 0, "nothing is undone before stop");
  stop();
  assert.deepEqual(log.cleared, ["handle-1"]);
  assert.equal(log.removed.length, 1);
  assert.equal(log.removed[0], log.added[0], "the very listener that was added is removed");
});

test("the wiring reads the current pending value on every tick, not the one at start", () => {
  let pending = false;
  const { environment, log } = fakeEnvironment({ pending: () => pending });
  startAutoRefresh(environment);
  log.intervals[0].callback();
  pending = true;
  log.intervals[0].callback();
  pending = false;
  log.intervals[0].callback();
  assert.equal(log.refreshes, 2);
});
