// Pure modules, loaded straight from the TypeScript sources (Node strips the types). They must not import
// each other at runtime, which is also why these tests need no Next.js server and run in about a second.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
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
  pageSlice,
  percent,
  ranFor,
  ratio,
  relative,
  secondsBetween,
  secondsSince,
  shortDuration,
  shortId,
  show,
  statusTone,
  statusWord,
  whole,
} from "../app/lib/format.ts";
import { sendsKeyInClear, untrustedCertificate } from "../app/lib/api-address.ts";
import { FILE_RULES, cappedStream, fileHeaders, fileKind, isFileProblem, isFromElsewhere } from "../app/lib/files.ts";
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
  reasonLabel,
  slotView,
  workerWord,
} from "../app/lib/fleet.ts";
import {
  parseArtifactPage,
  parseDownloadUrl,
  parseAttemptPage,
  parseEventPage,
  parseJob,
  parseJobDetail,
  parseJobPage,
  parseJobResult,
  parseJobStats,
  parsePool,
  parseWorker,
  parseWorkerPage,
  parseWorkflow,
  parseWorkflowDetail,
} from "../app/lib/guards.ts";
import { REFRESH_INTERVAL_MS, createRefresher, refreshesItself, startAutoRefresh } from "../app/lib/refresh-logic.ts";
import { MAX_CHARACTERS, MAX_LINES, readLog } from "../app/lib/job-log.ts";
import { headline, needsALook, newestOf } from "../app/lib/overview.ts";
import { OFFLINE_SECONDS, wentOffline } from "../app/lib/overview.ts";
import { parseTenantSettings } from "../app/lib/guards.ts";
import { readSettings } from "../app/lib/settings.ts";
import { MAX_CHARACTERS as MAX_RESULT_CHARACTERS, MAX_VALUES, readResult, resultRow, withoutValues } from "../app/lib/result.ts";
import { ERROR_SENTENCES, listedReason, ranSeconds, tellStory } from "../app/lib/story.ts";
import { JOB_STATES, WORKER_STATUSES } from "../app/lib/types.ts";
import { jobStats } from "./support/fake-api.mjs";
import { tenantSettings } from "./support/fake-api.mjs";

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
    "last_error_code",
    "last_run_duration_ms",
    "max_attempts",
    "run_started_at",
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

test("a job's detail says who may see its result, and never holds the result", () => {
  const detail = (changes) => {
    const { result_access, result_withheld } = parseJobDetail(jobRaw(changes));
    return [result_access, result_withheld];
  };
  assert.deepEqual(detail({}), [null, false], "an older API");
  assert.deepEqual(detail({ result_access: null, result_withheld: false }), ["not_said", false]);
  assert.deepEqual(detail({ result_access: "restricted", result_withheld: true }), ["restricted", true]);
  assert.deepEqual(detail({ result_access: "job_readers", result_withheld: "yes" }), ["job_readers", false]);
  for (const odd of ["Restricted", "", 1, {}, []]) assert.equal(detail({ result_access: odd })[0], "other");
  assert.equal(JSON.stringify(parseJobDetail(jobRaw({ result_access: "job_readers" }))).includes("SECRET"), false);
  assert.equal(parseJobDetail({ result_access: null }), undefined);
});

const resultRaw = (changes = {}) => ({
  job_id: "j1", status: "SUCCEEDED", result: { a: "SECRET" }, result_withheld: false, result_access: "job_readers", ...changes,
});

test("a result is kept only when somebody has said who may see it", () => {
  for (const access of ["job_readers", "restricted", "brand_new"]) {
    assert.deepEqual(parseJobResult(resultRaw({ result_access: access })).values, { a: "SECRET" }, access);
  }
  for (const changes of [{ result_access: null }, { result_access: undefined }, { result_withheld: true }]) {
    const found = parseJobResult(resultRaw(changes));
    assert.deepEqual([found.exists, found.values], [true, null]);
    assert.equal(JSON.stringify(found).includes("SECRET"), false);
  }
  assert.deepEqual(parseJobResult(resultRaw({ result: null })), {
    status: "SUCCEEDED", result_access: "job_readers", withheld: false, exists: false, values: null,
  });
  for (const wrong of [null, [], resultRaw({ result: [1] }), resultRaw({ result: "x" }), resultRaw({ result: undefined }), resultRaw({ result_withheld: undefined })]) {
    assert.equal(parseJobResult(wrong), undefined);
  }
});

test("a kind of access this dashboard does not know is not called restricted", () => {
  const { note, open } = resultRow({ status: "SUCCEEDED", result_access: "other", result_withheld: false });
  assert.deepEqual([note, open], ["What the workflow returned.", true]);
  assert.equal(withoutValues(parseJobResult(resultRaw({ result_access: "brand_new" })), true), null, "what the API gives is shown");
});

test("a job without a result says why, and claims nothing about a state it does not know", () => {
  const told = (status) => {
    const { told: first, lead } = withoutValues(parseJobResult(resultRaw({ status, result: null })), true);
    return `${first} ${lead ?? ""}`.trim();
  };
  const ended = { FAILED: "it failed", TIMED_OUT: "it ran out of time", CANCELLED: "it was cancelled" };
  for (const state of JOB_STATES) {
    if (state === "SUCCEEDED") assert.equal(told(state), "The job succeeded, but no result is stored for it.");
    else if (state in ended) assert(told(state).startsWith(`This job has no result, because ${ended[state]}.`), state);
    else assert.match(told(state), /^There is no result yet\. The job is still [a-z ]+\.$/, state);
  }
  for (const odd of [null, "toString", "BRAND_NEW"]) assert.match(told(odd), /does not know the state/);
});

test("a result is read as text, cut where it is too much, and warns of numbers that were rounded", () => {
  const read = (values) => readResult(values).shown;
  const one = (value) => read({ v: value })[0];
  assert.deepEqual(one("a <b>"), { name: "v", text: "a <b>", json: false, cut: false, rounded: false });
  assert.deepEqual([null, "", 0, false].map((value) => one(value).text), [null, "", "0", "false"]);
  assert.deepEqual([one([1]).text, one([1]).json], ["[\n  1\n]", true]);
  assert.deepEqual(read(JSON.parse('{"__proto__": 1, "constructor": 2}')).map(({ name, text }) => [name, text]), [
    ["__proto__", "1"],
    ["constructor", "2"],
  ]);

  const exact = "y".repeat(MAX_RESULT_CHARACTERS);
  assert.deepEqual([one(exact).text, one(exact).cut], [exact, false]);
  assert.deepEqual([one(`${exact}z`).text, one(`${exact}z`).cut], [exact, true]);
  assert.equal(one(`${exact.slice(1)}\u{1F600}`).text, exact.slice(1), "no half of a character is left");

  const many = Object.fromEntries(Array.from({ length: MAX_VALUES + 1 }, (_, index) => [`n${index}`, index]));
  assert.deepEqual([readResult(many).shown.length, readResult(many).total], [MAX_VALUES, MAX_VALUES + 1]);

  for (const number of ["9007199254740993", "-9007199254740993", "[{\"a\": 12345678901234567890}]"]) {
    assert.equal(one(JSON.parse(number)).rounded, true, number);
  }
  for (const fine of [9007199254740991, 1.5, "9007199254740993"]) assert.equal(one(fine).rounded, false, String(fine));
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
    { id: "v1", version: "1.0.0", enabled: true, retry_safe: null, result_access: null, created_at: null },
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

test("parseJobStats keeps the counts, works out the unknown states and drops the rest", () => {
  const raw = jobStats();
  assert.deepEqual(parseJobStats(raw), {
    as_of: Date.parse("2026-12-22T10:00:00Z"),
    total: 200001,
    by_status: raw.by_status,
    other: 1,
    queued_by_reason: raw.queued_by_reason,
    last_hour: { succeeded: 120, failed: 12, timed_out: 4, cancelled: 4 },
    last_day: { succeeded: 2800, failed: 300, timed_out: 100, cancelled: 100 },
  });
  // A state of a later API is counted as other, and its name is not kept. The windows are found by their length.
  const later = parseJobStats(
    jobStats({
      total: 200008,
      by_status: { ...raw.by_status, BRAND_NEW: 7 },
      ended: [{ window_seconds: 60, succeeded: 9, failed: 9, timed_out: 9, cancelled: 9 }, ...raw.ended.toReversed()],
    }),
  );
  assert.equal(later.other, 8);
  assert.deepEqual(Object.keys(later.by_status).sort(), [...JOB_STATES].sort());
  assert.equal(later.last_hour.succeeded, 120);
  assert.equal(later.last_day.succeeded, 2800);
});

test("parseJobStats rejects any count that is not a whole number from 0 up, and never makes it 0", () => {
  const raw = jobStats();
  const wrong = [undefined, null, -1, 1.5, "12", true, Number.NaN, Number.POSITIVE_INFINITY, 2 ** 53];
  for (const value of wrong) {
    const name = String(value);
    assert.equal(parseJobStats(jobStats({ total: value })), undefined, `total ${name}`);
    assert.equal(parseJobStats(jobStats({ other: value })), undefined, `other ${name}`);
    for (const state of JOB_STATES) {
      assert.equal(parseJobStats(jobStats({ by_status: { ...raw.by_status, [state]: value } })), undefined, `${state} ${name}`);
    }
    assert.equal(parseJobStats(jobStats({ queued_by_reason: [{ reason: null, count: value }] })), undefined, `reason ${name}`);
    for (const index of [0, 1]) {
      for (const outcome of ["succeeded", "failed", "timed_out", "cancelled"]) {
        const ended = raw.ended.map((entry, at) => (at === index ? { ...entry, [outcome]: value } : entry));
        assert.equal(parseJobStats(jobStats({ ended })), undefined, `${outcome} ${name}`);
      }
    }
  }
});

test("parseJobStats rejects a response with a part missing or that does not add up", () => {
  const raw = jobStats();
  for (const [name, value] of [
    ["null", null],
    ["a list", []],
    ["no states", jobStats({ by_status: null })],
    ["no time", jobStats({ as_of: undefined })],
    ["a time that is not one", jobStats({ as_of: "soon" })],
    ["reasons not a list", jobStats({ queued_by_reason: {} })],
    ["a reason entry that is not an object", jobStats({ queued_by_reason: [null] })],
    ["a reason left out", jobStats({ queued_by_reason: [{ count: 1 }] })],
    ["a reason that is not text", jobStats({ queued_by_reason: [{ reason: 5, count: 1 }] })],
    ["windows not a list", jobStats({ ended: null })],
    ["no last hour", jobStats({ ended: [raw.ended[1]] })],
    ["no last day", jobStats({ ended: [raw.ended[0]] })],
    ["a total below the sum of the states", jobStats({ total: 199999 })],
  ]) {
    assert.equal(parseJobStats(value), undefined, name);
  }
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
    TIMED_OUT: "warn",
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
  assert.equal(FLEET_CARD_CAP, 48);
});

test("online is ONLINE or BUSY; silent is ONLINE, BUSY or DRAINING with a stale heartbeat", () => {
  assert.deepEqual(WORKER_STATUSES.filter(isOnline), ["ONLINE", "BUSY"]);
  assert.deepEqual(WORKER_STATUSES.filter((status) => isSilent(status, true)), ["ONLINE", "BUSY", "DRAINING"]);
  assert.deepEqual(WORKER_STATUSES.filter((status) => isSilent(status, false)), []);
  assert.equal(isOnline(null), false);
  assert.equal(isSilent(null, true), false);
  assert.equal(isSilent("DRAINING", true, 1), true);
  for (const none of [0, null]) assert.equal(isSilent("DRAINING", true, none), false, "stopped after its drain");
  assert.equal(isSilent("DRAINING", false, 1), false);
  assert.equal(isSilent("ONLINE", true, 0), true);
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

test("a worker's status in words claims no more than the status, and an unknown one is not echoed", () => {
  for (const status of WORKER_STATUSES) assert.notEqual(workerWord(status, false), "Other / unknown", status);
  assert.equal(workerWord("ONLINE", false), "Online");
  assert.equal(workerWord("BUSY", true), "Quiet");
  assert.equal(workerWord("DRAINING", true), "Draining");
  for (const odd of [null, "toString", "BRAND_NEW"]) assert.equal(workerWord(odd, false), "Other / unknown");
});

test("failures need a look from a tenth of the last hour's jobs and from three", () => {
  const looks = (succeeded, failed, timed_out) =>
    needsALook({ workers: [], online: true, waiting: 5, lastHour: { succeeded, failed, timed_out, cancelled: 50 }, sessions: [], now: 0, ago: () => null });
  assert.equal(looks(27, 2, 1).length, 1, "exactly a tenth");
  assert.equal(looks(28, 2, 1).length, 0, "under a tenth");
  assert.equal(looks(0, 2, 0).length, 0, "all of them, but only two");
  assert.equal(looks(0, 0, 0).length, 0);
  assert.equal(looks(0, 0, 3)[0].href, "/jobs?status=TIMED_OUT");
  assert.equal(looks(0, 1, 2)[0].href, "/jobs?status=FAILED");
});

test("waiting jobs need a look only when it is known that no worker is online", () => {
  const looks = (online, waiting) => needsALook({ workers: [], online, waiting, lastHour: null, sessions: [], now: 0, ago: () => null }).map(({ what }) => what);
  assert.deepEqual(looks(false, 1), ["1 job waits, and no worker is online"]);
  assert.deepEqual(looks(false, 1200), ["1,200 jobs wait, and no worker is online"]);
  assert.deepEqual(looks(false, null), ["Jobs wait, and no worker is online"]);
  for (const [online, waiting] of [[false, 0], [true, 9], [null, 9]]) assert.deepEqual(looks(online, waiting), []);
});

test("a quiet worker's entry tells only what is known, and the heading rules out nothing it did not check", () => {
  const entry = { id: "w", name: "w", href: "/workers", status: "ONLINE", silent: true, seen: null, beat: null, active_jobs: null };
  const [look] = needsALook({ workers: [entry], online: true, waiting: 0, lastHour: null, sessions: [], now: 0, ago: () => null });
  assert.equal(look.detail, "the time of its last heartbeat cannot be read");
  assert.equal(headline(0, true), "Nothing needs you");
  assert.equal(headline(0, false), "Overview");
  assert.equal(headline(1, true), "1 thing needs you");
  assert.equal(headline(2, false), "At least 2 things need you");
});

test("the newest jobs of two lists, those without a time last", () => {
  const at = (id, created_at) => ({ id, created_at });
  const lists = [[at("c", "2026-12-15T10:03:00Z"), at("a", "2026-12-15T10:01:00Z")], [at("x", null), at("b", "2026-12-15T10:02:00Z")]];
  assert.deepEqual(newestOf(lists, 3).map(({ id }) => id), ["c", "b", "a"]);
  assert.deepEqual(newestOf(lists, 9).map(({ id }) => id), ["c", "b", "a", "x"]);
});

test("a share never rounds to all or nothing, and numbers have commas", () => {
  assert.deepEqual(
    [[0, 9], [9, 9], [2800, 3200], [1, 1000], [999, 1000], [99, 100]].map(([part, all]) => percent(part, all)),
    ["0%", "100%", "88%", "Less than 1%", "More than 99%", "99%"],
  );
  assert.equal(whole(1234567), "1,234,567");
});

test("how long a job ran is said only when it is known", () => {
  const now = Date.parse("2026-12-15T10:10:00Z");
  const ran = (change) =>
    ranFor({ status: "FAILED", attempt_count: 1, last_run_duration_ms: null, run_started_at: null, last_error_code: null, ...change }, now);
  assert.equal(ran({ last_run_duration_ms: 0 }), "< 1 s");
  assert.equal(ran({ status: "CANCELLED", last_run_duration_ms: 8000 }), "8 s");
  assert.equal(ran({ attempt_count: 0 }), "never ran");
  assert.equal(ran({ last_error_code: "WORKER_LOST" }), "not known");
  assert.equal(ran({}), null);
  assert.equal(ran({ status: "RUNNING", run_started_at: "2026-12-15T10:09:19Z" }), "running for 41 s");
  assert.equal(ran({ status: "RUNNING", run_started_at: "2026-12-15T10:11:00Z" }), "running for less than a second");
  for (const status of ["QUEUED", "RETRY_PENDING", "BRAND_NEW", null]) assert.equal(ran({ status, attempt_count: 0 }), null, status);
});

test("a list gives a reason only for a job that failed or timed out, in the job page's words", () => {
  const reason = (status, last_error_code, attempt_count = 1) => listedReason({ status, last_error_code, attempt_count });
  assert.equal(reason("FAILED", "WORKER_LOST"), ERROR_SENTENCES.WORKER_LOST);
  assert.equal(reason("TIMED_OUT", "DEADLINE_PASSED"), ERROR_SENTENCES.DEADLINE_PASSED);
  assert.equal(reason("TIMED_OUT", "DEADLINE_PASSED", 2), "Its deadline passed before its last attempt began.");
  assert.equal(reason("FAILED", "toString"), "The run ended with an error this page does not know.");
  for (const [status, code] of [["FAILED", null], ["FAILED", " "], ["CANCELLED", "WORKER_LOST"], [null, "WORKER_LOST"]]) {
    assert.equal(reason(status, code), null);
  }
});

test("waiting reasons get fixed labels, unlisted ones are merged, most common first", () => {
  const reasons = [
    { reason: "NO_FREE_CAPACITY", count: 1300 },
    { reason: "BRAND_NEW_REASON", count: 800 },
    { reason: null, count: 732 },
    { reason: "constructor", count: 700 },
    { reason: "WORKFLOW_CHECKSUM_MISMATCH", count: 6 },
    { reason: "NO_WORKER_ONLINE", count: 5 },
    { reason: "NO_COMPATIBLE_WORKER", count: 4 },
    { reason: "WORKFLOW_NOT_ADVERTISED", count: 3 },
    { reason: "REQUIREMENTS_UNSUPPORTED", count: 2 },
    { reason: "WORKFLOW_DISABLED", count: 1 },
  ];
  assert.deepEqual(reasonCounts(reasons), [
    { label: "Other reason", count: 1500 },
    { label: "No free capacity", count: 1300 },
    { label: "Not checked yet", count: 732 },
    { label: "Workflow code not confirmed", count: 6 },
    { label: "No worker online", count: 5 },
    { label: "No compatible worker", count: 4 },
    { label: "Workflow not advertised", count: 3 },
    { label: "Requirements unsupported", count: 2 },
    { label: "Workflow disabled", count: 1 },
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

test("a lost run has no duration: its two times come from two clocks", () => {
  const events = [
    ev(0, "job.queued", "QUEUED"),
    ev(10, "job.dispatched", "DISPATCHED", "a1"),
    ev(20, "job.started", "RUNNING", "a1"),
    ev(90, "job.failed", "FAILED", "a1"),
  ];
  const lost = { ...att("a1", 1, 20, 90, "WORKER_LOST"), status: "LOST" };
  assert.equal(flightPath(events, [lost], "FAILED", NOW).lanes[0].ran, null);
  assert.equal(ranSeconds(lost), null);
  assert.equal(ranSeconds({ ...lost, status: "FAILED" }), 70);
  assert.equal(ranSeconds({ ...lost, status: "FAILED", finished_at: at(10) }), null);
});

test("job states are in words, and an unknown one and a worker's status stay as sent", () => {
  assert.deepEqual(JOB_STATES.map((state) => statusWord(state)), [
    "Waiting",
    "Sent to worker",
    "Running",
    "Stopping",
    "Waiting to retry",
    "Succeeded",
    "Failed",
    "Cancelled",
    "Timed out",
  ]);
  for (const other of ["BRAND_NEW", "constructor", "", null]) assert.equal(statusWord(other), other);
  for (const status of WORKER_STATUSES) assert.equal(statusWord(status, "worker"), status);
  assert.deepEqual([0, 0.99, 1, 252].map((seconds) => shortDuration(seconds)), ["< 1 s", "< 1 s", "1 s", "4m 12s"]);
  assert.equal(shortDuration(0.2, true), "less than a second");
});

/** A job of one attempt: waited 2 s, was accepted within a second, and ended at 11 s. */
const run = (ending, { code = null, message = null, attempt = {}, progress = true, closing = {}, status, max = 1 } = {}) => {
  const last = ev(11, ending, status, "a1");
  Object.assign(last.payload, closing);
  const progressed = (seconds, text) => ({ ...ev(seconds, "job.progress", undefined, "a1"), payload: { percent: 50, message: text } });
  return {
    status,
    maxAttempts: max,
    attempts: [{ ...att("a1", 1, 3603, 3611, code), status, error_message: message, outcome_unknown: false, ...attempt }],
    allAttempts: true,
    events: [
      ev(0, "job.queued", "QUEUED"),
      ev(2, "job.dispatched", "DISPATCHED", "a1"),
      ev(2.4, "job.accepted", undefined, "a1"),
      ev(3, "job.started", "RUNNING", "a1"),
      ...(progress ? [progressed(4, "browser ready"), progressed(4, "running workflow")] : []),
      last,
    ],
    now: NOW + 60_000,
    words: (seconds) => shortDuration(seconds, true),
  };
};
const leadOf = (story) => story.lead.map((piece) => (typeof piece === "string" ? piece : `<${piece.worker}>`)).join("");
const stepsOf = (story) => story.steps.map(({ mark, text, note, seconds }) => [mark, text, note ?? null, seconds]);
const NOT_FOUND = "demo workflow failed: Page.goto: net::ERR_NAME_NOT_RESOLVED";

test("a run that was not given its session is not told as a session that needs a reset", () => {
  const byWorker = tellStory(run("job.failed", { status: "FAILED", code: "SESSION_UNAVAILABLE", message: "words" }));
  assert.equal(byWorker.told, "The run could not be given its browser session.");
  assert.match(byWorker.advice.join(" "), /if it shows Ready, submit the job again/);
  assert.doesNotMatch(byWorker.advice.join(" "), /reset/i);
  assert.equal(byWorker.reported.by, "worker");
  // The server ends a job after handing its run back too often.
  const byServer = tellStory(run("job.failed", { status: "FAILED", code: "SESSION_UNAVAILABLE", message: "words", attempt: { status: "REJECTED" } }));
  assert.equal(byServer.reported.by, "server");
});

test("a failed job is told as in the approved design", () => {
  const story = tellStory(run("job.failed", { status: "FAILED", code: "WORKFLOW_ERROR", message: NOT_FOUND }));
  assert.equal(story.tone, "bad");
  assert.equal(story.told, "The page could not be opened: no server was found under its name.");
  assert.equal(
    leadOf(story),
    "The job waited 2 s and then ran for 8 s on <worker-a1>. The browser started normally. The run failed while the workflow was opening a page. This was its only allowed run.",
  );
  assert.equal(story.advice.length, 2);
  assert.deepEqual(story.reported, { by: "worker", code: "WORKFLOW_ERROR", message: NOT_FOUND });
  assert.deepEqual(stepsOf(story), [
    ["done", "Waited for a free worker", null, 2],
    ["done", "Sent to", "the worker accepted it", 0.4],
    ["done", "Browser started", null, 1],
    ["failed", "Workflow ran, and failed", "while opening a page", 7],
    ["none", "Result", "none, because the workflow failed", null],
  ]);
  assert.deepEqual([story.endedAt, story.ranSeconds, story.runningSeconds], [at(11), 8, null]);
});

test("a succeeded job is told as in the approved design", () => {
  const story = tellStory(run("job.completed", { status: "SUCCEEDED" }));
  assert.equal(story.tone, "good");
  assert.equal(story.told, "The workflow finished and returned a result.");
  assert.equal(
    leadOf(story),
    "The job waited 2 s and then ran for 8 s on <worker-a1>. The browser started normally. It worked on the first attempt.",
  );
  assert.deepEqual(stepsOf(story).slice(-2), [["done", "Workflow ran", null, 7], ["done", "Result saved", null, null]]);
  assert.equal(story.reported, null);
});

test("every reason the scheduler gives for a waiting job has a label of its own", () => {
  const source = readFileSync(new URL("../../api/browserfleet_api/scheduler/eligibility.py", import.meta.url), "utf8");
  const codes = [...source.matchAll(/^([A-Z_]+) = "\1"/gm)].map((match) => match[1]);
  assert(codes.includes("NO_FREE_CAPACITY") && codes.includes("TENANT_LIMIT_REACHED"), "the codes are found");
  const labels = codes.map(reasonLabel);
  assert.equal(labels.includes("Other reason"), false, labels.join(", "));
  assert.equal(new Set(labels).size, codes.length);
});

test("every error code of the API has a sentence, and no sentence is for a code it does not have", () => {
  const source = readFileSync(new URL("../../api/browserfleet_api/jobs/categories.py", import.meta.url), "utf8");
  const codes = [...source.matchAll(/^    "([A-Z_]+)": ErrorCategory\./gm)].map((match) => match[1]);
  assert(codes.length > 10, "the codes are found");
  assert.deepEqual(Object.keys(ERROR_SENTENCES).sort(), codes.sort());
  for (const code of codes) {
    const story = tellStory(run("job.failed", { status: "FAILED", code }));
    assert.equal(story.told, ERROR_SENTENCES[code], code);
  }
});

test("known reasons of a workflow failure are told, and anything else only as the worker's words", () => {
  const told = (message) => tellStory(run("job.failed", { status: "FAILED", code: "WORKFLOW_ERROR", message })).told;
  for (const [message, expected] of [
    ["Page.goto: net::ERR_CONNECTION_REFUSED", /its server refused the connection/],
    ["x: Page.goto: net::ERR_CERT_DATE_INVALID", /certificate/],
    ["x: Page.goto: TimeoutError", /^The page did not load in time\.$/],
    ["x: Locator.click: TimeoutError", /^Something on the page was not there, or not ready, in time\.$/],
    ["x: TimeoutError", /^A step of the workflow did not finish in time\.$/],
    ["x: Page.goto: invalid URL", /its address is not valid/],
    ["'url' must be an http or https address", /not a web address/],
  ]) {
    assert.match(told(message), expected, message);
  }
  for (const message of [null, "", "net::ERR_BRAND_NEW", "net::ERR_constructor", "x: Page.goto: net::ERR_TO_STRING", "<b>TimeoutError"]) {
    assert.equal(told(message), "The workflow reported a failure.", String(message));
  }
  for (const code of ["BRAND_NEW", "constructor", "__proto__"]) {
    const story = tellStory(run("job.failed", { status: "FAILED", code, message: "words" }));
    assert.equal(story.told, "The run ended with an error this page does not know.");
    assert.deepEqual(story.reported, { by: "worker", code, message: "words" });
  }
});

test("a report that is missing leaves its step out, and is not taken for a browser that did not start", () => {
  const story = tellStory(run("job.failed", { status: "FAILED", code: "EXECUTION_ERROR", progress: false }));
  assert.equal(story.told, "The run failed before the worker reported that the browser was ready.");
  assert.deepEqual(story.steps.map((step) => step.text), ["Waited for a free worker", "Sent to", "Result"]);
  assert.equal(tellStory(run("job.failed", { status: "FAILED", code: "EXECUTION_ERROR" })).told, ERROR_SENTENCES.EXECUTION_ERROR);

  // The API records no progress while a cancel is pending.
  const input = run("job.failed", { status: "FAILED", code: "EXECUTION_ERROR", progress: false });
  const events = input.events.toSpliced(-1, 0, ev(5, "job.cancel_requested", "CANCEL_REQUESTED"));
  assert.equal(tellStory({ ...input, events }).told, ERROR_SENTENCES.EXECUTION_ERROR);
  const stopping = tellStory({ ...input, status: "CANCEL_REQUESTED", events: events.slice(0, -1) });
  assert.equal(stopping.steps.at(-1).text, "Run is being stopped");
  const going = tellStory({ ...input, status: "RUNNING", events: input.events.slice(0, -1) });
  assert.deepEqual(stepsOf(going).at(-1).slice(0, 3), ["open", "Run is going on", "the worker has not reported yet that the browser is ready"]);
});

test("a lost worker: no duration is made up, and a late answer is told beside the job's own end", () => {
  const lost = { status: "FAILED", code: "WORKER_LOST", closing: { error_code: "WORKER_LOST" } };
  const story = tellStory(run("job.failed", { ...lost, attempt: { status: "LOST", outcome_unknown: true } }));
  assert.equal(story.told, "Its worker stopped answering. What the run had done is not known.");
  assert.equal(story.ranSeconds, null);
  assert.match(leadOf(story), /then ran on <worker-a1>\. How long it ran is not known\./);
  assert.match(leadOf(story), /Part of the work may already have been done\./);
  assert.equal(story.reported.by, "server");

  const late = tellStory(run("job.failed", { ...lost, code: null, attempt: { status: "SUCCEEDED" } }));
  assert.equal(late.told, ERROR_SENTENCES.WORKER_LOST);
  assert.match(leadOf(late), /reported later that this run had finished its work\. The job itself stays failed\./);
  assert.deepEqual(late.reported, { by: "server", code: "WORKER_LOST", message: null });
  const waiting = { ...lost, status: "RETRY_PENDING", code: null, attempt: { status: "SUCCEEDED" } };
  assert.match(leadOf(tellStory(run("job.retry_scheduled", waiting))), /The job itself still waits to be tried again\./);

  // The worker never said that it began.
  const silent = tellStory(run("job.failed", { ...lost, attempt: { status: "LOST", started_at: null, outcome_unknown: true } }));
  assert.match(leadOf(silent), /was then allowed to begin on <worker-a1>\. Whether it began is not known\./);
  assert.doesNotMatch(leadOf(silent), /\bran\b/);
});

test("a run that finished its work late is told after a retry too, whatever came of it", () => {
  const first = { ...att("a0", 1, 1, 2, "WORKER_LOST"), status: "SUCCEEDED", outcome_unknown: false };
  const retried = (ending, fields) => {
    const input = run(ending, fields);
    return { ...input, maxAttempts: 2, attempts: [first, { ...input.attempts[0], attempt_number: 2 }] };
  };
  const good = leadOf(tellStory(retried("job.completed", { status: "SUCCEEDED" })));
  assert.match(good, /An earlier run had already finished its work, as its worker reported later\. So the work was done more than once\./);
  const bad = leadOf(tellStory(retried("job.failed", { status: "FAILED", code: "WORKFLOW_ERROR" })));
  assert.match(bad, /An earlier run had already finished its work, as its worker reported later\. A retry repeats it\./);
  const going = leadOf(tellStory({ ...retried("job.completed", { status: "SUCCEEDED" }), status: "QUEUED" }));
  assert.match(going, /An earlier run had already finished its work/);
  assert.doesNotMatch(going, /more than once|A retry/);
  assert.doesNotMatch(leadOf(tellStory(run("job.completed", { status: "SUCCEEDED" }))), /earlier run/);

  const lost = { status: "FAILED", code: "WORKER_LOST", closing: { error_code: "WORKER_LOST" }, attempt: { status: "SUCCEEDED" } };
  assert.match(leadOf(tellStory(run("job.failed", { ...lost, code: null }))), /The job itself stays failed\. A retry repeats the work\./);
});

test("a lost run that its worker hands back later never began, and is not back in the queue", () => {
  const attempt = { status: "REJECTED", started_at: null };
  const handedBack = { code: "DISPATCH_REJECTED", message: "no grant arrived", progress: false, closing: { error_code: "WORKER_LOST" }, attempt };
  for (const [status, ending] of [["FAILED", "job.failed"], ["CANCELLED", "job.cancelled"], ["RETRY_PENDING", "job.retry_scheduled"]]) {
    const story = tellStory(run(ending, { ...handedBack, status }));
    assert.match(leadOf(story), /The worker reported later that it never began\./, status);
    assert.doesNotMatch(`${story.told} ${leadOf(story)}`, /queue|not known|may already/, status);
    assert.equal(story.steps[1].note, "it reported later that the job never began there");
  }
});

test("a job that ends while it waits is not explained by an older run", () => {
  const failed = run("job.retry_scheduled", { status: "RETRY_PENDING", code: "WORKFLOW_ERROR", message: NOT_FOUND });
  const pending = tellStory(failed);
  assert.equal(pending.told, "The job waits to be tried again.");
  assert.match(leadOf(pending), /no server was found under its name\.$/);
  assert.deepEqual(stepsOf(pending).at(-1), ["open", "Waiting to be tried again", null, 49]);

  const overdue = ev(40, "job.timed_out", "TIMED_OUT");
  overdue.payload.error_code = "DEADLINE_PASSED";
  const deadline = tellStory({ ...failed, status: "TIMED_OUT", events: [...failed.events, ev(20, "job.retry_ready", "QUEUED"), overdue] });
  assert.equal(deadline.told, "Its deadline passed before it could be tried again.");
  const before = "It had run before, on <worker-a1>. How that ended: The page could not be opened: no server was found under its name.";
  assert.equal(leadOf(deadline), `It waited 20 s and was not sent to a worker in that time. ${before}`);
  assert.equal(deadline.steps.at(-1).note, "none, because it was not run again");
  assert.deepEqual([deadline.ranSeconds, deadline.reported], [null, { by: "server", code: "DEADLINE_PASSED", message: null }]);

  const cancelled = tellStory({ ...failed, status: "CANCELLED", events: [...failed.events, ev(20, "job.cancelled", "CANCELLED")] });
  assert.equal(cancelled.told, "It was cancelled while it waited to be tried again.");
  assert.equal(leadOf(cancelled), before, "it was not in the queue, so no waiting time is made up");
  assert.equal(cancelled.steps[0].text, "Waited to be tried again");
  assert.equal(cancelled.reported, null);

  const refused = ev(21, "job.failed", "FAILED");
  refused.payload.error_code = "JOB_NOT_DISPATCHABLE";
  const attempts = [{ ...failed.attempts[0], outcome_unknown: true }];
  const unsent = tellStory({ ...failed, attempts, status: "FAILED", events: [...failed.events, ev(20, "job.retry_ready", "QUEUED"), refused] });
  assert.match(unsent.told, /could not be sent to a worker again\.$/);
  assert.match(leadOf(unsent), /It had run before, .* Part of the work may already have been done\.$/);

  // Sent out again, but not begun: the run before is still told.
  const second = { ...att("a2", 2, null, 3640, "CANCELLED_BEFORE_START"), status: "CANCELLED", outcome_unknown: false };
  const again = tellStory({
    ...failed,
    status: "CANCELLED",
    attempts: [...attempts, second],
    events: [...failed.events, ev(20, "job.retry_ready", "QUEUED"), ev(30, "job.dispatched", "DISPATCHED", "a2"), ev(40, "job.cancelled", "CANCELLED", "a2")],
  });
  assert.equal(again.told, "It was cancelled before its workflow started again.");
  assert.match(leadOf(again), /^Attempt 2 waited 10 s and was sent to <worker-a2>, but its workflow did not start there\. It had run before, on <worker-a1>\./);
  assert.match(leadOf(again), /may already have been done/);

  // Without the events, the latest attempt is only believed if its code can have ended the job.
  const unsure = tellStory({ ...failed, status: "TIMED_OUT", events: null });
  assert.deepEqual([unsure.told, unsure.steps, unsure.reported], ["It ran out of time.", null, null]);
});

test("a cancel before the start, a job that goes on and a job that never left the queue", () => {
  const before = tellStory(
    run("job.cancelled", { status: "CANCELLED", code: "CANCELLED_BEFORE_START", progress: false, attempt: { started_at: null } }),
  );
  assert.equal(before.told, ERROR_SENTENCES.CANCELLED_BEFORE_START);
  assert.match(leadOf(before), /was sent to <worker-a1>, but its workflow did not start there\./);
  assert.equal(before.ranSeconds, null);

  const { events, ...rest } = run("job.failed", { status: "FAILED" });
  const running = tellStory({ ...rest, status: "RUNNING", events: events.slice(0, -1) });
  assert.deepEqual([running.told, running.runningSeconds, running.ranSeconds], ["The job is running.", 57, null]);
  assert.deepEqual(stepsOf(running).at(-1), ["open", "Workflow is running", null, 56]);

  const refused = ev(5, "job.failed", "FAILED");
  refused.payload.error_code = "JOB_NOT_DISPATCHABLE";
  const never = tellStory({ ...rest, attempts: [], events: [events[0], refused] });
  assert.equal(never.told, ERROR_SENTENCES.JOB_NOT_DISPATCHABLE);
  assert.doesNotMatch(leadOf(never), /before/);
  assert.deepEqual(never.steps.map((step) => step.text), ["Could not be sent to a worker", "Result"]);
});

test("a story is told from nothing, and hostile text selects nothing", () => {
  const nothing = { maxAttempts: null, attempts: [], allAttempts: true, events: [], now: NOW, words: String };
  for (const status of [...JOB_STATES, null, "BRAND_NEW", "__proto__"]) {
    const story = tellStory({ ...nothing, status });
    assert(story.told.length > 0, String(status));
    assert.equal(story.told.includes("BRAND_NEW"), false);
    assert(tellStory({ ...nothing, status, events: null, attempts: null, allAttempts: false }).told.length > 0);
  }
  assert.equal(tellStory({ ...nothing, status: "FAILED" }).told, "The job failed. No error details are recorded for this job.");
  const story = tellStory({
    ...nothing,
    status: "FAILED",
    events: [ev(0, "job.dispatched", "constructor", "x"), ev(null, "job.failed", "FAILED", "__proto__")],
  });
  assert.deepEqual([story.ranSeconds, story.endedAt], [null, null]);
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

test("an artifact keeps only its attempt, type, size, checksum and time", () => {
  const page = parseArtifactPage({
    items: [{ id: "a", artifact_type: "screenshot", size_bytes: 5, checksum: "c", created_at: "t", content_type: "image/png", object_key: "k", url: "u", attempt_id: "x" }],
  });
  assert.deepEqual(page?.items, [
    { id: "a", attempt_id: "x", artifact_type: "screenshot", size_bytes: 5, checksum: "c", created_at: "t", download_withheld: false },
  ]);
  assert.equal(parseArtifactPage({ items: [{ id: "a", size_bytes: "5", checksum: {} }] })?.items[0].size_bytes, null);
  assert.equal(parseArtifactPage({ items: [{ id: "a", download_withheld: true }] })?.items[0].download_withheld, true);
  assert.equal(parseArtifactPage({ items: "wrong" }), undefined);
});

test("a download link is an http address or nothing", () => {
  assert.equal(parseDownloadUrl({ url: "https://s.example/a?sig=1" }), "https://s.example/a?sig=1");
  for (const url of ["file:///etc/passwd", "javascript:alert(1)", "/a", "https://", 5, null, undefined]) {
    assert.equal(parseDownloadUrl({ url }), undefined, String(url));
  }
  assert.equal(parseDownloadUrl(null), undefined);
});

test("only the three known kinds of file are passed on, each with fixed headers", () => {
  assert.deepEqual(["screenshot", "log", "trace"].map(fileKind), ["screenshot", "log", "trace"]);
  for (const other of [null, "", "html", "constructor", "Screenshot"]) assert.equal(fileKind(other), null, String(other));
  assert.deepEqual(fileHeaders("trace", "11111111-1111-4111-8111-111111111111"), {
    "Content-Type": "application/zip",
    "Content-Disposition": 'attachment; filename="job-11111111-trace.zip"',
    "Cache-Control": "private, no-store",
  });
  assert.deepEqual(Object.keys(FILE_RULES).filter((kind) => FILE_RULES[kind].inline), ["screenshot"]);
  assert.deepEqual(["gone", "toString", ["gone"], undefined].map(isFileProblem), [true, false, false, false]);
});

test("a request of another website is known by its header", () => {
  assert.deepEqual([null, "same-origin", "none"].map(isFromElsewhere), [false, false, false]);
  assert.deepEqual(["cross-site", "same-site", "", "x"].map(isFromElsewhere), [true, true, true, true]);
});

test("a stored file is passed on up to its limit, and a broken one tells nothing about storage", async () => {
  const bytes = (count) => new Uint8Array(count);
  const source = (...parts) => ({
    read: async () => {
      const value = parts.shift();
      if (value instanceof Error) throw value;
      return value ? { done: false, value } : { done: true };
    },
  });
  const read = async (stream) => (await new Response(stream).arrayBuffer()).byteLength;
  let stops = 0;
  const stop = () => (stops += 1);
  assert.equal(await read(cappedStream(bytes(4), source(bytes(6)), 10, stop)), 10);
  assert.equal(await read(cappedStream(bytes(0), source(), 10, stop)), 0);
  assert.equal(stops, 0);
  await assert.rejects(read(cappedStream(bytes(4), source(bytes(7)), 10, stop)), /larger than its kind allows/);
  await assert.rejects(read(cappedStream(bytes(11), source(), 10, stop)), /larger than its kind allows/);
  assert.equal(stops, 2, "the transfer from storage is ended");
  await assert.rejects(read(cappedStream(bytes(1), source(new Error("https://storage/SIGNED")), 10, stop)), (error) => {
    assert.doesNotMatch(String(error.stack), /SIGNED/);
    return /cut off/.test(error.message);
  });
  await cappedStream(bytes(1), source(bytes(1)), 10, stop).cancel();
  assert.equal(stops, 3, "a reader who leaves ends the transfer");
});

const logLine = (event, more = {}) =>
  JSON.stringify({ timestamp: "2026-12-26T09:46:33.102Z", event, message: "raw text", job_id: "JOB-ID", attempt_number: 1, ...more });
const oneLine = (text) => readLog(text, (bytes) => `${bytes} bytes`).lines[0];

test("a log is told in sentences, and a workflow's own lines as they are", () => {
  const told = (event, more) => {
    const { text, details, bad } = oneLine(logLine(event, more));
    return [text, details, bad];
  };
  assert.equal(oneLine(logLine("run.granted")).time, "09:46:33.102");
  assert.deepEqual(told("browser.started", { duration_ms: 1120 }), ["The browser started", "took 1.1 s", false]);
  assert.deepEqual(told("workflow.failed", { message: "No such button" }), ["The workflow failed", "No such button", true]);
  assert.deepEqual(told("trace.saved", { size_bytes: 9 }), ["The recording was saved", "9 bytes", false]);
  assert.deepEqual(told("run.finished", { outcome: "failed", error_code: "TIMEOUT", duration_ms: 61_000 }), [
    "The run ended: failed",
    "TIMEOUT, ran 1m 1s",
    true,
  ]);
  assert.deepEqual(told("run.finished", { outcome: "completed" }), ["The run ended: succeeded", null, false]);
  assert.deepEqual(told("step", { message: "Opened page 2", page: 2, worker_id: "W", odd: { a: 1 } }), ["Opened page 2", "page 2", false]);
  assert.deepEqual(told("constructor", { message: "" }), ["constructor", null, false]);
  assert.deepEqual(told("run.finished", { outcome: "toString" }), ["raw text", "outcome toString", false]);
});

test("a log that is broken, hostile or huge is still only text", () => {
  for (const raw of ["not json", "[1]", "null", "5", '{"event":']) {
    assert.deepEqual(oneLine(raw), { time: null, text: raw, details: null, bad: false }, raw);
  }
  assert.equal(oneLine(logLine("x", { timestamp: "yesterday" })).time, null);
  assert.equal(oneLine("y".repeat(1024 ** 2)).text.length, MAX_CHARACTERS + 1);
  const { lines, more } = readLog("a\n\n".repeat(MAX_LINES + 3), String);
  assert.deepEqual([lines.length, more], [MAX_LINES, 3]);
  assert.deepEqual(readLog("", String), { lines: [], more: 0 });
});

test("the login page, a log and a result do not refresh themselves", () => {
  assert.deepEqual(["/login", "/jobs/j/log/a", "/jobs/j/result"].map(refreshesItself), [false, false, false]);
  assert.deepEqual(["/", "/jobs", "/jobs/j", "/workers/log", "/jobs/result"].map(refreshesItself), [true, true, true, true, true]);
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

test("a certificate that is not trusted is told apart from an API that is not there", () => {
  const failed = (code) => new TypeError("fetch failed", { cause: Object.assign(new Error("x"), { code }) });
  for (const code of [
    "DEPTH_ZERO_SELF_SIGNED_CERT",
    "SELF_SIGNED_CERT_IN_CHAIN",
    "UNABLE_TO_VERIFY_LEAF_SIGNATURE",
    "UNABLE_TO_GET_ISSUER_CERT_LOCALLY",
    "CERT_HAS_EXPIRED",
    "ERR_TLS_CERT_ALTNAME_INVALID",
  ]) {
    assert.equal(untrustedCertificate(failed(code)), true, code);
  }
  for (const other of [failed("ECONNREFUSED"), failed(undefined), new TypeError("fetch failed"), null, "CERT_HAS_EXPIRED"]) {
    assert.equal(untrustedCertificate(other), false);
  }
});

test("plain http is only for this machine, however its address is written", () => {
  for (const url of [
    "http://127.0.0.1:8000",
    "HTTP://LOCALHOST:8000",
    "http://127.8.9.10",
    "http://127.1",
    "http://127.0.0.1.",
    "http://[::1]:8000",
    "http://[0:0:0:0:0:0:0:1]",
    "https://fleet.example",
    "https://10.0.0.5:8443/fleet",
  ]) {
    assert.equal(sendsKeyInClear(new URL(url)), false, url);
  }
  for (const url of [
    "http://fleet.example",
    "HTTP://API:8000",
    "http://10.0.0.5:8000",
    "http://128.0.0.1",
    "http://0.0.0.0:8000",
    "http://[::]:8000",
    "http://[fd00::1]",
    "http://[::ffff:127.0.0.1]",
    "http://host.docker.internal:8000",
    "http://localhost.:8000",
    "http://api.localhost",
    "http://localhost.example.com",
    "http://127.0.0.1.example.com",
    "http://127.0.0.1@fleet.example",
  ]) {
    assert.equal(sendsKeyInClear(new URL(url)), true, url);
  }
});

// The worker page: its words, its charts and the two responses behind them.
import { parseUsageHistory, parseWorkerDetail } from "../app/lib/guards.ts";
import { usageChart } from "../app/lib/usage-chart.ts";
import {
  alsoReported,
  kindText,
  offersOf,
  percentOf,
  placementAnswer,
  sizeText,
  withoutHeaded,
} from "../app/lib/worker-words.ts";

const HEARD = { text: "6 s ago", valid: true };
const answerTo = (placement, context = {}) =>
  placementAnswer(
    { can_take_jobs: false, reason: null, job_limit: 4, ...placement },
    { active: 2, heard: HEARD, headlessOnly: false, ...context },
  );

test("a worker that can take jobs says how many more", () => {
  const yes = (context, placement) => answerTo({ can_take_jobs: true, ...placement }, context).answer;
  assert.equal(yes({ active: 2 }), "It can take 2 more jobs.");
  assert.equal(yes({ active: 3 }), "It can take 1 more job.");
  assert.equal(yes({ active: 0 }), "It can take 4 jobs.");
  assert.equal(yes({ active: 0, headlessOnly: true }, { job_limit: 1 }), "It can take 1 job, headless only.");
  // Read at different moments, or not known: no number rather than a wrong one.
  assert.equal(yes({ active: 4 }), "It can take jobs.");
  assert.equal(yes({ active: null }), "It can take jobs.");
  assert.equal(yes({}, { job_limit: null }), "It can take jobs.");
});

test("each reason has its own words, and one that is not known is not passed through", () => {
  const reasons = [
    "DISABLED",
    "DRAINING",
    "ERROR",
    "NOT_CONNECTED",
    "UNSUPPORTED_VERSION",
    "OFFERS_NOTHING",
    "FULL",
    "POOL_FULL",
    "TENANT_LIMIT_REACHED",
  ];
  const unknown = answerTo({ reason: "constructor" });
  assert.equal(unknown.answer, "It cannot take jobs.");
  assert.deepEqual(answerTo({ reason: null }), unknown);
  const answers = reasons.map((reason) => answerTo({ reason }).answer);
  assert.equal(new Set([...answers, unknown.answer]).size, reasons.length + 1);

  assert.equal(answerTo({ reason: "FULL", job_limit: 1 }).answer, "It is full right now. Its only browser is busy.");
  assert.equal(answerTo({ reason: "FULL", job_limit: null }).answer, "It is full right now. All its browsers are busy.");
  assert.match(answerTo({ reason: "DRAINING" }, { active: 1 }).why, /^It finishes the job it has/);
  assert.match(answerTo({ reason: "DRAINING" }, { active: 0 }).why, /^It takes no new job/);
  const lost = (heard) => answerTo({ reason: "NOT_CONNECTED" }, { heard }).why;
  assert.match(lost(HEARD), /^It was last heard from 6 s ago\. Check/);
  assert.match(lost({ text: "never", valid: false }), /^It has not been heard from yet\. Check/);
  assert.match(lost({ text: "invalid date", valid: false }), /^Check/);
});

test("the platform, size and load are in words only when they are known", () => {
  assert.equal(kindText("windows", "windows_native"), "Windows, installed directly");
  assert.equal(kindText("windows", "docker"), null);
  assert.equal(kindText(null, null), null);
  assert.equal(sizeText({ cpu_cores: 1, memory_mb: 512 }), "1 CPU core, 512 MB memory");
  assert.equal(sizeText({ cpu_cores: 2, memory_mb: 2560 }), "2 CPU cores, 2.5 GB memory");
  assert.equal(sizeText({ cpu_cores: "2" }), null);
  assert.equal(percentOf({ cpu: 0.005 }, "cpu"), 1);
  for (const bad of [undefined, null, "0.5", -0.1, 1.1, Number.NaN]) assert.equal(percentOf({ cpu: bad }, "cpu"), null);
});

test("a list that is missing, empty or odd is told apart, and odd values are kept as sent", () => {
  const offers = offersOf({ browsers: [], execution_modes: ["headless", 5], workflows: [{ name: "a" }] });
  assert.deepEqual(offers.browsers, []);
  assert.equal(offers.modes, "unreadable");
  assert.equal(offers.sessions, "missing");
  assert.equal(offers.workflows, "unreadable");
  assert.deepEqual(offersOf({ browsers: ["constructor"] }).browsers, ["constructor"]);

  const reported = JSON.parse('{"browsers": [], "execution_modes": 5, "session_modes": null, "features": [], "__proto__": 1}');
  assert.deepEqual(
    alsoReported({ capabilities: reported, resource_capacity: { cpu_cores: "8" }, resource_usage: { cpu: 0.5, disk: 0.1 } }),
    [
      { name: "execution_modes", value: 5 },
      { name: "__proto__", value: 1 },
      { name: "resource_capacity.cpu_cores", value: "8" },
      { name: "resource_usage.disk", value: 0.1 },
    ],
  );

  // Checksums are for the API, as `features` is; a form that cannot be read is kept as sent.
  const also = (workflow_checksums) =>
    alsoReported({ capabilities: { workflow_checksums }, resource_capacity: {}, resource_usage: {} });
  assert.deepEqual(also({ demo: { "1.0.0": "sha256:0a" } }), []);
  assert.deepEqual(also({}), []);
  for (const odd of ["x", ["x"], { demo: "x" }, { demo: { "1.0.0": 5 } }]) {
    assert.deepEqual(also(odd), [{ name: "workflow_checksums", value: odd }]);
  }
});

test("only a Windows worker that names its modes is said to lack headed", () => {
  const of = (environment, execution_modes) => withoutHeaded({ environment, capabilities: { execution_modes } });
  assert.equal(of("windows_native", ["headless"]), true);
  assert.equal(of("windows_native", ["headless", "headed"]), false);
  assert.equal(of("windows_native", undefined), false);
  assert.equal(of("docker", ["headless"]), false);
});

test("the placement is kept only with a real yes or no", () => {
  const placement = (value) => parseWorkerDetail({ id: "w1", placement: value }).placement;
  assert.deepEqual(placement({ can_take_jobs: false, reason: "FULL", job_limit: 4, secret: 1 }), {
    can_take_jobs: false,
    reason: "FULL",
    job_limit: 4,
  });
  assert.deepEqual(placement({ can_take_jobs: true, reason: null, job_limit: 1.5 }).job_limit, null);
  for (const odd of [undefined, null, "yes", {}, { can_take_jobs: "true" }]) assert.equal(placement(odd), null);
  assert.equal(parseWorkerDetail({ name: "no id" }), undefined);
});

const DAY_END = "2026-12-26T12:00:00Z";
const bucketAt = (minutesAgo, values = {}) => ({
  from: new Date(Date.parse(DAY_END) - minutesAgo * 60_000).toISOString(),
  cpu_avg: 0.5,
  cpu_max: 0.75,
  memory_avg: 0.5,
  memory_max: 0.5,
  active_jobs_max: 1,
  ...values,
});
const history = (items, overrides = {}) => ({
  as_of: DAY_END,
  window_seconds: 86400,
  bucket_seconds: 600,
  items,
  ...overrides,
});

test("the usage history is rejected when it cannot be drawn, and a bad reading becomes none", () => {
  const parsed = parseUsageHistory(history([bucketAt(10, { cpu_avg: 1.5, cpu_max: "1", active_jobs_max: -1, extra: 1 })]));
  assert.deepEqual(parsed.items, [
    { from: bucketAt(10).from, cpu_avg: null, cpu_max: null, memory_avg: 0.5, memory_max: 0.5, active_jobs_max: null },
  ]);
  assert.deepEqual(parseUsageHistory(history([])).items, []);
  const rejected = [
    null,
    history("odd"),
    history([null]),
    history([bucketAt(10, { from: "yesterday" })]),
    history([], { as_of: null }),
    history([], { window_seconds: 604800 }),
    history([], { bucket_seconds: 0 }),
    history(Array.from({ length: 146 }, () => bucketAt(10))),
  ];
  for (const value of rejected) assert.equal(parseUsageHistory(value), undefined, JSON.stringify(value)?.slice(0, 80));
});

const cpuChart = (items, overrides) =>
  usageChart(history(items, overrides), (bucket) => ({ average: bucket.cpu_avg, highest: bucket.cpu_max }), 1);

test("a chart draws one reading as a short line and the rest of the day as a gap", () => {
  const chart = cpuChart([bucketAt(10)]);
  assert.equal(chart.average, "M595.8 50.0L600.0 50.0");
  assert.equal(chart.highest, "M595.8 25.0L600.0 25.0");
  assert.equal(chart.area, "M595.8 50.0L600.0 50.0L600.0 100.0L595.8 100.0Z");
  assert.deepEqual(chart.gaps, [{ x: 0, width: 595.8 }]);
  assert.equal(chart.gapSeconds, 86400 - 600);
  assert.deepEqual(chart.numbers, { average: 0.5, highest: 0.75 });
});

test("a chart breaks its line at a gap, whatever the order of the buckets", () => {
  const chart = cpuChart([bucketAt(10), bucketAt(720), bucketAt(20), bucketAt(30, { cpu_avg: null, cpu_max: null })]);
  assert.equal((chart.average.match(/M/g) ?? []).length, 2);
  assert.equal(chart.gaps.length, 2);
  assert.equal(chart.gaps[0].width, 300, "from 24 to 12 hours ago");
  assert.equal(chart.gapSeconds, 86400 - 3 * 600);
});

test("a chart stays inside its window and calls neither end of the day a gap", () => {
  // As the API answers at 12:03: the oldest bucket began before the window, and the current one is not over.
  const items = Array.from({ length: 145 }, (_, index) => bucketAt(1440 - index * 10));
  const chart = cpuChart(items, { as_of: "2026-12-26T12:03:00Z" });
  assert.deepEqual(chart.gaps, []);
  assert.equal(chart.gapSeconds, 0);
  assert.match(chart.average, /^M0\.0 50\.0L/);
  assert.match(chart.average, /L600\.0 50\.0$/);
  // The current bucket has no sample yet.
  assert.deepEqual(cpuChart(items.slice(0, -1), { as_of: "2026-12-26T12:03:00Z" }).gaps, []);
});

test("a chart without a reading has no line, one gap and no numbers, and a value over the top stays inside", () => {
  const empty = cpuChart([]);
  assert.equal(empty.average + empty.highest + empty.area, "");
  assert.deepEqual(empty.gaps, [{ x: 0, width: 600 }]);
  assert.equal(empty.numbers, null);
  const high = usageChart(history([bucketAt(10)]), () => ({ average: 9, highest: 9 }), 4);
  assert.equal(high.average, "M595.8 0.0L600.0 0.0");
});

test("a worker went offline in the last 24 hours only if it is off now and was heard from in that time", () => {
  const gone = (change) => wentOffline([{ status: "OFFLINE", age: 7200, stale: true, silent: false, ...change }]).length;
  assert.equal(OFFLINE_SECONDS, 86400);
  assert.equal(gone({}), 1);
  assert.equal(gone({ age: 5, stale: false }), 1, "it said goodbye a moment ago");
  assert.equal(gone({ age: 86400 }), 1);
  assert.equal(gone({ age: 86401 }), 0);
  assert.equal(gone({ age: null }), 0, "never heard from, or at a time that cannot be read");
  assert.equal(gone({ status: "DRAINING" }), 1, "drained, then stopped");
  assert.equal(gone({ status: "DRAINING", age: 5, stale: false }), 0, "still draining");
  assert.equal(gone({ status: "DRAINING", silent: true }), 0, "it holds jobs, so it needs a look");
  for (const status of WORKER_STATUSES.filter((name) => name !== "OFFLINE" && name !== "DRAINING")) {
    assert.equal(gone({ status }), 0, status);
  }
  for (const status of [null, "BRAND_NEW"]) assert.equal(gone({ status }), 0, String(status));
  const all = [300, 5, 7200].map((age) => ({ status: "OFFLINE", age, stale: age > 60, silent: false }));
  assert.deepEqual(wentOffline(all).map(({ age }) => age), [5, 300, 7200], "the latest first");
});

test("settings that are missing or odd are invalid, never no limit or for ever", () => {
  const good = tenantSettings();
  assert.deepEqual(parseTenantSettings({ ...good, secret: "x" }), good, "only the known fields are copied");
  const kept = (days, source) => ({ artifact_retention: { days, source } });
  for (const [days, source] of [[1, "tenant"], [null, "forever"], [null, "default"], [30, "default"]]) {
    assert(parseTenantSettings(tenantSettings(kept(days, source))), `${days} ${source}`);
  }
  assert(parseTenantSettings(tenantSettings({ max_concurrent_jobs: null })));
  for (const odd of [
    null,
    [],
    {},
    ...[undefined, 0, -1, 1.5, "10", true].map((max_concurrent_jobs) => tenantSettings({ max_concurrent_jobs })),
    ...[[undefined, "default"], [0, "tenant"], ["30", "tenant"], [30, "BRAND_NEW"], [30, undefined], [null, "tenant"], [30, "forever"]].map(
      (pair) => tenantSettings(kept(...pair)),
    ),
    tenantSettings({ artifact_retention: null }),
    ...[null, { allowed: "true", max_days: 7 }, { allowed: true }, { allowed: true, max_days: null }, { max_days: 7 }].map((traces) =>
      tenantSettings({ traces }),
    ),
  ]) {
    assert.equal(parseTenantSettings(odd), undefined, JSON.stringify(odd));
  }
});

test("each setting says its value and where it comes from", () => {
  const read = (change) => Object.fromEntries(readSettings(tenantSettings(change)).map((setting) => [setting.id, setting]));
  const files = (days, source) => read({ artifact_retention: { days, source } }).files;
  assert.equal(read({}).jobs.value, "10 jobs");
  assert.equal(read({ max_concurrent_jobs: 1 }).jobs.value, "1 job");
  assert.equal(read({ max_concurrent_jobs: 1200 }).jobs.value, "1,200 jobs");
  assert.equal(read({ max_concurrent_jobs: null }).jobs.value, "No limit");
  assert.deepEqual([files(1, "tenant").value, files(1, "tenant").why], ["1 day", "This period was set for this tenant."]);
  assert.match(files(30, "default").why, /^This is the default of this installation/);
  assert.deepEqual([files(null, "default").value, files(null, "forever").value], ["Forever", "Forever"]);
  assert.match(files(null, "default").why, /this installation has no default/);
  assert.match(files(null, "forever").why, /was set for this tenant/);
  assert.equal(read({ traces: { allowed: true, max_days: 1 } }).traces.value, "Allowed, kept for 1 day");
  assert.equal(read({}).traces.value, "Not allowed");
});
