// Pure modules, loaded straight from the TypeScript sources (Node strips the types). They must not import
// each other at runtime, which is also why these tests need no Next.js server and run in about a second.
import assert from "node:assert/strict";
import test from "node:test";
import {
  PLACEHOLDER,
  attemptError,
  countByStatus,
  countLabel,
  formatBytes,
  formatDuration,
  formatUtc,
  heartbeat,
  isMissing,
  json,
  label,
  overviewJobTotals,
  pageSlice,
  ratio,
  relative,
  secondsBetween,
  secondsSince,
  shortId,
  show,
  statusTone,
} from "../app/lib/format.ts";
import { LANE_CAP, finishedAfter, flightPath } from "../app/lib/flight-path.ts";
import {
  FLEET_CARD_CAP,
  SLOT_CAP,
  WORKER_JOBS_CAP,
  couldBeActiveJobs,
  fleetOrder,
  isOnline,
  isSilent,
  reasonCounts,
  slotView,
} from "../app/lib/fleet.ts";
import {
  parseArtifactPage,
  parseAttemptPage,
  parseEventPage,
  parseJob,
  parseJobPage,
  parsePool,
  parseWorker,
  parseWorkerPage,
  parseWorkflow,
  parseWorkflowDetail,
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
    "scheduling_reason",
    "status",
    "updated_at",
    "version",
    "workflow_family_id",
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

test("workflow flags stay unknown unless they are booleans, and hidden version fields are dropped", () => {
  assert.equal(parseWorkflow({ id: "f1", enabled: false })?.enabled, false);
  for (const enabled of [undefined, null, "true", 0]) assert.equal(parseWorkflow({ id: "f1", enabled })?.enabled, null);
  const detail = parseWorkflowDetail({
    id: "f1",
    name: "a",
    enabled: true,
    versions: [{ id: "v1", version: "1.0.0", enabled: true, package_ref: "p", entrypoint: "e", checksum: "c", config_schema: {} }],
  });
  assert.deepEqual(detail?.versions, [
    { id: "v1", version: "1.0.0", enabled: true, retry_safe: null, created_at: null },
  ]);
  assert.equal(parseWorkflowDetail({ id: "f1" }), undefined, "no versions list");
  assert.equal(parseWorkflowDetail({ id: "f1", versions: [{}] }), undefined, "a version without an id");
  assert.equal(parseWorkflowDetail(null), undefined);
});

test("parsePool coerces its fields", () => {
  assert.deepEqual(parsePool({ id: "p1", name: 3, description: { x: 1 }, labels: "odd", max_concurrency: "4" }), {
    id: "p1",
    name: "3",
    description: null,
    labels: {},
    max_concurrency: null,
    created_at: null,
  });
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

test("statusTone gives each known status a tone from a closed set and never passes text through", () => {
  const job = Object.fromEntries(JOB_STATES.map((state) => [state, statusTone(state, "job")]));
  assert.deepEqual(job, {
    QUEUED: "neutral",
    DISPATCHED: "info",
    RUNNING: "info",
    CANCEL_REQUESTED: "warn",
    RETRY_PENDING: "warn",
    SUCCEEDED: "success",
    FAILED: "danger",
    CANCELLED: "neutral",
    TIMED_OUT: "danger",
  });
  const workers = Object.fromEntries(WORKER_STATUSES.map((status) => [status, statusTone(status, "worker")]));
  assert.deepEqual(workers, {
    REGISTERING: "neutral",
    ONLINE: "success",
    BUSY: "info",
    DRAINING: "warn",
    OFFLINE: "neutral",
    DISABLED: "neutral",
    ERROR: "danger",
  });
  for (const hostile of [null, "", "__proto__", "constructor", "toString", "failed", '"><img src=x onerror=1>', "ONLINE"]) {
    assert.equal(statusTone(hostile, "job"), "unknown", String(hostile));
  }
});

test("times are written in UTC and durations in the two largest units", () => {
  assert.equal(formatUtc("2026-12-15T10:00:00.123456+00:00"), "2026-12-15 10:00:00 UTC");
  assert.equal(formatUtc("2026-12-15T15:30:00+05:30"), "2026-12-15 10:00:00 UTC");
  for (const bad of [null, undefined, "", "garbage", "2026-13-45T99:00:00Z", 12]) assert.equal(formatUtc(bad), null);
  assert.deepEqual([0, 48, 60, 252, 7500, 90000].map(formatDuration), ["0 s", "48 s", "1m 0s", "4m 12s", "2 h 5 min", "1 d 1 h"]);
  for (const bad of [-1, Number.NaN, Number.POSITIVE_INFINITY]) assert.equal(formatDuration(bad), PLACEHOLDER);
  assert.equal(shortId("2b81e0d4-0000-4000-8000-000000000000"), "2b81e0d4");
});

test("slot boxes are clamped and never drawn from huge, missing or impossible numbers", () => {
  assert.deepEqual(slotView(1, 2), { boxes: 2, busy: 1 });
  assert.deepEqual(slotView(5, 2), { boxes: 2, busy: 2 }, "more active than the maximum");
  assert.deepEqual(slotView(-3, 4), { boxes: 4, busy: 0 });
  assert.deepEqual(slotView(2.7, 3.2), { boxes: 3, busy: 2 });
  assert.deepEqual(slotView(null, 2), { boxes: 2, busy: 0 });
  assert.deepEqual(slotView(1, SLOT_CAP), { boxes: SLOT_CAP, busy: 1 });
  for (const max of [SLOT_CAP + 1, 2 ** 31 - 1, null, 0, -1]) {
    assert.deepEqual(slotView(3, max), { boxes: 0, busy: 0 }, String(max));
  }
});

test("the fleet lists silent workers first, then by status, keeping the API order within each", () => {
  const entry = (name, status, silent = false) => ({ name, status, silent });
  const ordered = fleetOrder([
    entry("off", "OFFLINE"),
    entry("on-1", "ONLINE"),
    entry("odd", "BRAND_NEW"),
    entry("disabled", "DISABLED"),
    entry("registering", "REGISTERING"),
    entry("drain", "DRAINING"),
    entry("busy", "BUSY"),
    entry("on-2", "ONLINE"),
    entry("error", "ERROR"),
    entry("quiet", "ONLINE", true),
    entry("none", null),
  ]);
  assert.deepEqual(
    ordered.map((item) => item.name),
    ["quiet", "error", "busy", "drain", "on-1", "on-2", "registering", "off", "disabled", "odd", "none"],
  );
  assert.equal(FLEET_CARD_CAP, 24);
});

test("online is ONLINE or BUSY; silent is ONLINE, BUSY or DRAINING with a stale heartbeat", () => {
  assert.deepEqual(WORKER_STATUSES.filter(isOnline), ["ONLINE", "BUSY"]);
  assert.deepEqual(WORKER_STATUSES.filter((status) => isSilent(status, true)), ["ONLINE", "BUSY", "DRAINING"]);
  assert.deepEqual(WORKER_STATUSES.filter((status) => isSilent(status, false)), []);
  assert.equal(isOnline(null), false);
  assert.equal(isSilent(null, true), false);
});

test("a list can be one worker's active jobs only if it is short enough and every row is in an active state", () => {
  const rows = (count, status = "RUNNING") => Array.from({ length: count }, () => ({ status }));
  assert.equal(WORKER_JOBS_CAP, 100);
  assert.equal(couldBeActiveJobs([]), true);
  assert.equal(couldBeActiveJobs(rows(WORKER_JOBS_CAP)), true);
  assert.equal(couldBeActiveJobs(rows(WORKER_JOBS_CAP + 1)), false);
  assert.deepEqual(
    JOB_STATES.filter((status) => couldBeActiveJobs([{ status: "RUNNING" }, { status }])),
    ["DISPATCHED", "RUNNING", "CANCEL_REQUESTED"],
  );
  assert.equal(couldBeActiveJobs(rows(1, "BRAND_NEW")), false);
  assert.equal(couldBeActiveJobs(rows(1, null)), false);
});

test("waiting reasons are counted under fixed labels, most common first", () => {
  const jobs = [
    "NO_FREE_CAPACITY",
    "NO_FREE_CAPACITY",
    "NO_WORKER_ONLINE",
    "NO_COMPATIBLE_WORKER",
    "WORKFLOW_NOT_ADVERTISED",
    "REQUIREMENTS_UNSUPPORTED",
    "WORKFLOW_DISABLED",
    null,
    "BRAND_NEW_REASON",
    "constructor",
  ].map((scheduling_reason) => ({ scheduling_reason }));
  assert.deepEqual(reasonCounts(jobs), [
    { label: "No free capacity", count: 2 },
    { label: "Other reason", count: 2 },
    { label: "No worker online", count: 1 },
    { label: "No compatible worker", count: 1 },
    { label: "Workflow not advertised", count: 1 },
    { label: "Requirements unsupported", count: 1 },
    { label: "Workflow disabled", count: 1 },
    { label: "Not checked yet", count: 1 },
  ]);
  assert.deepEqual(reasonCounts([]), []);
});

test("parseJob keeps the scheduling reason as text or nothing", () => {
  assert.equal(parseJob(jobRaw({ scheduling_reason: "NO_FREE_CAPACITY" })).scheduling_reason, "NO_FREE_CAPACITY");
  assert.equal(parseJob(jobRaw({ scheduling_reason: { x: 1 } })).scheduling_reason, null);
  assert.equal(parseJob(jobRaw()).scheduling_reason, null);
});

const at = (seconds) => new Date(NOW + seconds * 1000).toISOString();
const ev = (seconds, event_type, to_status, attempt_id = null) => ({
  id: `${event_type}-${seconds}`,
  event_type,
  attempt_id,
  created_at: seconds === null ? null : at(seconds),
  payload: to_status === undefined ? {} : { to_status },
});
const att = (id, attempt_number, started = null, finished = null, error_code = null) => ({
  id,
  error_code,
  attempt_number,
  worker_id: `worker-${id}`,
  started_at: started === null ? null : at(started),
  finished_at: finished === null ? null : at(finished),
});
const rounded = (segments) => segments.map(({ kind, left, width }) => [kind, Math.round(left), Math.round(width)]);

test("the flight path draws queue time, a lost attempt and a failed run on event times", () => {
  const events = [
    ev(0, "job.queued", "QUEUED"),
    ev(20, "job.dispatched", "DISPATCHED", "a1"),
    ev(40, "job.rejected", "QUEUED", "a1"),
    ev(50, "job.dispatched", "DISPATCHED", "a2"),
    ev(52, "job.accepted", undefined, "a2"),
    ev(52, "job.started", "RUNNING", "a2"),
    ev(100, "job.failed", "FAILED", "a2"),
  ];
  // The worker's clock is an hour ahead: it gives the duration, never a position.
  const path = flightPath(events, [att("a1", 1), att("a2", 2, 3652, 3700)], "FAILED", NOW + 9_999_000);
  assert.deepEqual(rounded(path.queue), [["wait", 0, 20], ["wait", 40, 10]]);
  assert.deepEqual(rounded(path.lanes[0].segments), [["lost", 20, 20]]);
  assert.deepEqual(rounded(path.lanes[1].segments), [["handoff", 50, 2], ["fail", 52, 48]]);
  assert.deepEqual(path.lanes.map((lane) => [lane.number, lane.ran, lane.started]), [[1, null, false], [2, 48, true]]);
  assert.equal(path.end - path.start, 100_000, "a finished job's timeline stops at its last event");
  assert.equal(finishedAfter(events, "FAILED", at(1)), 99);
  assert.equal(finishedAfter(events, "RUNNING", at(1)), null);
  assert.equal(finishedAfter(events, "SUCCEEDED", at(1)), null, "the terminal event is missing");
});

test("a run held for a retry closes its lane as a failed run", () => {
  const events = [
    ev(0, "job.queued", "QUEUED"),
    ev(10, "job.dispatched", "DISPATCHED", "a1"),
    ev(20, "job.started", "RUNNING", "a1"),
    ev(30, "job.retry_scheduled", "RETRY_PENDING", "a1"),
    ev(60, "job.retry_ready", "QUEUED"),
    ev(70, "job.dispatched", "DISPATCHED", "a2"),
    ev(80, "job.started", "RUNNING", "a2"),
  ];
  const path = flightPath(events, [att("a1", 1), att("a2", 2)], "RUNNING", NOW + 100_000);
  assert.deepEqual(path.lanes[0].segments.map((s) => [s.kind, s.seconds]), [["handoff", 10], ["fail", 10]]);
  assert.deepEqual(path.queue.map((s) => [s.kind, s.seconds]), [["wait", 10], ["wait", 10]]);
});

test("an attempt handed back or cancelled after the grant never ran", () => {
  // job.started is written when the server grants the run, before the worker has begun.
  const granted = [
    ev(0, "job.queued", "QUEUED"),
    ev(10, "job.dispatched", "DISPATCHED", "a1"),
    ev(20, "job.accepted", undefined, "a1"),
    ev(20, "job.started", "RUNNING", "a1"),
  ];
  const endings = [
    [[ev(60, "job.rejected", "QUEUED", "a1")], "QUEUED"],
    [[ev(30, "job.cancel_requested", "CANCEL_REQUESTED"), ev(60, "job.cancelled", "CANCELLED", "a1")], "CANCELLED"],
  ];
  for (const [ending, status] of endings) {
    const [lane] = flightPath([...granted, ...ending], [att("a1", 1)], status, NOW + 100_000).lanes;
    assert.deepEqual(lane.segments.map((segment) => [segment.kind, segment.seconds]), [["lost", 50]], status);
    assert.equal(lane.started, false, status);
  }
});

test("a run that a cancel stopped is drawn as a run, not as a lost attempt", () => {
  const events = [
    ev(0, "job.queued", "QUEUED"),
    ev(10, "job.dispatched", "DISPATCHED", "a1"),
    ev(20, "job.started", "RUNNING", "a1"),
    ev(30, "job.cancel_requested", "CANCEL_REQUESTED", "a1"),
    ev(60, "job.cancelled", "CANCELLED", "a1"),
  ];
  const attempts = [att("a1", 1, 20, 60, "CANCELLED_DURING_RUN")];
  const [lane] = flightPath(events, attempts, "CANCELLED", NOW + 100_000).lanes;
  assert.deepEqual(lane.segments.map((segment) => [segment.kind, segment.seconds]), [["handoff", 10], ["stopped", 40]]);
  assert.equal(lane.started, true);

  // The workflow had not begun: still an attempt that never ran.
  const unrun = [att("a1", 1, null, 60, "CANCELLED_BEFORE_START")];
  const [never] = flightPath(events, unrun, "CANCELLED", NOW + 100_000).lanes;
  assert.deepEqual(never.segments.map((segment) => segment.kind), ["lost"]);
  assert.equal(never.started, false);
});

test("a run whose worker was lost while a cancel was pending is drawn as a run", () => {
  const closing = ev(90, "job.cancelled", "CANCELLED", "a1");
  closing.payload.error_code = "WORKER_LOST";
  const events = [
    ev(0, "job.queued", "QUEUED"),
    ev(10, "job.dispatched", "DISPATCHED", "a1"),
    ev(20, "job.started", "RUNNING", "a1"),
    ev(30, "job.cancel_requested", "CANCEL_REQUESTED", "a1"),
    closing,
  ];
  const laneFor = (error_code, started = 20) =>
    flightPath(events, [att("a1", 1, started, 90, error_code)], "CANCELLED", NOW + 100_000).lanes[0];
  // A late report replaces the attempt's code: none after a success, the worker's own after a failure.
  for (const code of ["WORKER_LOST", null, "JOB_TIMEOUT", "CANCELLED_DURING_RUN"]) {
    const lane = laneFor(code);
    assert.deepEqual(lane.segments.map((segment) => [segment.kind, segment.seconds]), [["handoff", 10], ["stopped", 70]], code);
    assert.equal(lane.started, true, code);
  }
  // The worker came back and said that the workflow had never begun.
  for (const code of ["CANCELLED_BEFORE_START", "DISPATCH_REJECTED"]) {
    const lane = laneFor(code, null);
    assert.deepEqual(lane.segments.map((segment) => segment.kind), ["lost"], code);
    assert.equal(lane.started, false, code);
  }
});

test("an unfinished job's timeline runs on to now and keeps the open segment", () => {
  const running = flightPath(
    [ev(0, "job.queued", "QUEUED"), ev(10, "job.dispatched", "DISPATCHED", "a1"), ev(20, "job.started", "RUNNING", "a1")],
    [att("a1", 1, 20)],
    "RUNNING",
    NOW + 100_000,
  );
  assert.deepEqual(rounded(running.lanes[0].segments), [["handoff", 10, 10], ["run", 20, 80]]);
  const waiting = flightPath([ev(0, "job.queued", "QUEUED")], [], "QUEUED", NOW + 60_000);
  assert.deepEqual(rounded(waiting.queue), [["wait", 0, 100]]);
  const offered = flightPath(
    [ev(0, "job.queued", "QUEUED"), ev(30, "job.dispatched", "DISPATCHED", "a1")],
    [],
    "DISPATCHED",
    NOW + 60_000,
  );
  assert.deepEqual(rounded(offered.lanes[0].segments), [["handoff", 50, 50]]);
  assert.equal(offered.lanes[0].number, null, "an attempt that was not listed has no number");
});

test("missing, reversed and identical times never give NaN or a negative width", () => {
  const shapes = [
    [ev(null, "job.queued", "QUEUED"), ev(10, "job.dispatched", "DISPATCHED", "a1"), ev(20, "job.failed", "FAILED", "a1")],
    [ev(30, "job.queued", "QUEUED"), ev(10, "job.dispatched", "DISPATCHED", "a1"), ev(5, "job.failed", "FAILED", "a1")],
    [ev(0, "job.queued", "QUEUED"), ev(0, "job.dispatched", "DISPATCHED", "a1"), ev(0, "job.failed", "FAILED", "a1")],
    [ev(0, "job.queued", "QUEUED"), ev(null, "job.dispatched", "DISPATCHED", "a1")],
  ];
  for (const events of shapes) {
    const path = flightPath(events, [att("a1", 1, 50, 40)], "FAILED", NOW);
    const segments = path ? [...path.queue, ...path.lanes.flatMap((lane) => lane.segments)] : [];
    for (const { left, width, seconds } of segments) {
      for (const value of [left, width, seconds]) assert(Number.isFinite(value) && value >= 0, String(value));
      assert(left + width <= 100.000001);
    }
    assert.equal(path?.lanes[0]?.ran ?? null, null, "a finish before the start gives no duration");
  }
  assert.equal(flightPath([], [], "QUEUED", NOW), null);
  assert.equal(flightPath([ev(null, "job.queued", "QUEUED")], [], "QUEUED", NOW), null);
});

test("hostile event text only selects nothing", () => {
  const events = [
    ev(0, "job.queued", "__proto__"),
    ev(5, "job.dispatched", { evil: 1 }, "constructor"),
    ev(10, "<script>", "toString", "constructor"),
  ];
  const path = flightPath(events, [], "<img>", NOW + 20_000);
  assert.deepEqual(path.queue, []);
  assert.deepEqual(path.lanes.map((lane) => lane.segments.map((segment) => segment.kind)), [["handoff"]]);
});

test("only the last attempts get a lane", () => {
  const events = Array.from({ length: LANE_CAP + 3 }, (_, index) =>
    ev(index, "job.dispatched", "DISPATCHED", `a${index}`),
  );
  const path = flightPath(events, [], "DISPATCHED", NOW + 100_000);
  assert.equal(path.lanes.length, 10);
  assert.equal(path.hiddenLanes, 3);
  assert.equal(path.lanes[0].id, "a3");
});

test("parseEvent keeps the attempt id as text or nothing", () => {
  const parse = (attempt_id) => parseEventPage({ items: [{ id: "e1", attempt_id }] }).items[0].attempt_id;
  assert.equal(parse("a1"), "a1");
  assert.equal(parse({ x: 1 }), null);
  assert.equal(parse(null), null);
});

test("parseJob keeps the workflow family id as text or nothing", () => {
  assert.equal(parseJob(jobRaw({ workflow_family_id: "f-1" }))?.workflow_family_id, "f-1");
  assert.equal(parseJob(jobRaw({ workflow_family_id: { x: 1 } }))?.workflow_family_id, null);
});

test("an artifact keeps only type, size, checksum and time", () => {
  const page = parseArtifactPage({
    items: [{ id: "a", artifact_type: "screenshot", size_bytes: 5, checksum: "c", created_at: "t", content_type: "image/png", object_key: "k", url: "u", attempt_id: "x" }],
  });
  assert.deepEqual(page?.items, [{ id: "a", artifact_type: "screenshot", size_bytes: 5, checksum: "c", created_at: "t" }]);
  assert.equal(parseArtifactPage({ items: [{ id: "a", size_bytes: "5", checksum: {} }] })?.items[0].size_bytes, null);
  assert.equal(parseArtifactPage({ items: "wrong" }), undefined);
});

test("an attempt's duration needs both times, in order", () => {
  assert.equal(secondsBetween("2026-12-15T10:00:00Z", "2026-12-15T10:04:12Z"), 252);
  assert.equal(secondsBetween("2026-12-15T10:00:00Z", "2026-12-15T10:00:00Z"), 0);
  for (const [from, to] of [
    [null, "2026-12-15T10:00:00Z"],
    ["2026-12-15T10:00:00Z", null],
    ["2026-12-15T10:00:01Z", "2026-12-15T10:00:00Z"],
    ["garbage", "2026-12-15T10:00:00Z"],
    ["", ""],
  ]) {
    assert.equal(secondsBetween(from, to), null, `${from} to ${to}`);
  }
});

test("sizes are written in binary units, and anything impossible as a placeholder", () => {
  assert.deepEqual([0, 12, 1023, 1024, 48213, 1024 ** 2, 5 * 1024 ** 3].map(formatBytes), [
    "0 B",
    "12 B",
    "1023 B",
    "1.0 KiB",
    "47.1 KiB",
    "1.0 MiB",
    "5.0 GiB",
  ]);
  for (const bad of [null, -1, Number.NaN, Number.POSITIVE_INFINITY]) assert.equal(formatBytes(bad), PLACEHOLDER);
});
