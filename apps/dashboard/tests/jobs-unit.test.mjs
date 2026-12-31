// The jobs list and the strip of a job, worked out without a server.
import assert from "node:assert/strict";
import test from "node:test";
import { LANE_CAP, flightPath, runStrip } from "../app/lib/flight-path.ts";
import { barScale, barWidths, groupJobs, hasEnded, jobTimes, jobToShow, jobsHref, timesWords } from "../app/lib/job-list.ts";
import { ERROR_SENTENCES, leavesOpen, listedTold, tellStory } from "../app/lib/story.ts";
import { JOB_STATES } from "../app/lib/types.ts";

const START = Date.parse("2026-12-15T10:00:00Z");
const at = (seconds) => new Date(START + seconds * 1000).toISOString();
const NOW = START + 100_000;

test("the address of the list holds what is chosen and nothing else", () => {
  assert.equal(jobsHref({}), "/jobs");
  assert.equal(jobsHref({ offset: 0 }), "/jobs");
  assert.equal(jobsHref({ status: "FAILED", family: "f", offset: 50, job: "j" }), "/jobs?status=FAILED&workflow_id=f&offset=50&job=j");
  assert.equal(jobsHref({ job: "a&b=c" }), "/jobs?job=a%26b%3Dc");
});

test("jobs are in two groups in the order they came, and a state not known here has not ended", () => {
  const list = ["FAILED", "RUNNING", "BRAND_NEW", "SUCCEEDED", null].map((status) => ({ status }));
  assert.deepEqual(
    groupJobs(list).map(({ title, jobs }) => [title, jobs.map(({ status }) => status)]),
    [["Not ended yet", ["RUNNING", "BRAND_NEW", null]], ["Ended", ["FAILED", "SUCCEEDED"]]],
  );
  assert.deepEqual(groupJobs([]), []);
  assert.deepEqual(JOB_STATES.filter(hasEnded), ["SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT"]);
});

test("the job that is shown first is the newest that went wrong, else the first row", () => {
  const list = ["SUCCEEDED", "TIMED_OUT", "RUNNING", "FAILED"].map((status, id) => ({ status, id }));
  assert.equal(jobToShow(list, false).id, 1);
  assert.equal(jobToShow(list, true).id, 3, "an older API lists the oldest first");
  assert.equal(jobToShow([list[0], list[2]], false).id, 2, "the group of jobs that go on is drawn first");
  assert.equal(jobToShow([], false), undefined);
});

const times = (change) =>
  jobTimes({ status: "SUCCEEDED", attempt_count: 1, created_at: at(0), updated_at: at(60), run_started_at: null, last_run_duration_ms: null, ...change }, NOW);

test("the parts of a job's time are said only when they are known", () => {
  assert.deepEqual(times({ last_run_duration_ms: 40_000 }), { before: 20, run: 40, waitedOnly: true, ran: true });
  assert.equal(times({ last_run_duration_ms: 90_000 }).before, 0, "two clocks never give less than nothing");
  assert.equal(times({ last_run_duration_ms: 1000, attempt_count: 2 }).waitedOnly, false);
  assert.deepEqual(times({ status: "RUNNING", run_started_at: at(30) }), { before: 30, run: 70, waitedOnly: true, ran: true });
  assert.deepEqual(times({ status: "QUEUED", attempt_count: 0 }), { before: 100, run: null, waitedOnly: true, ran: false });
  assert.deepEqual(times({ status: "CANCELLED", attempt_count: 0 }), { before: 60, run: null, waitedOnly: true, ran: false });
  const unknown = [{}, { last_run_duration_ms: -1 }, { status: "RUNNING" }, { status: "RETRY_PENDING" }, { created_at: null }, { created_at: "soon" }, { updated_at: at(-5) }];
  for (const change of unknown) assert.equal(times(change), null, JSON.stringify(change));
});

test("the words beside a bar say what is known, and that earlier attempts are part of the wait", () => {
  const words = (change) => timesWords(times(change), change.status ?? "SUCCEEDED", (seconds) => `${seconds} s`);
  assert.equal(words({ last_run_duration_ms: 40_000 }), "It waited 20 s and ran for 40 s.");
  assert.match(words({ last_run_duration_ms: 40_000, attempt_count: 3 }), /earlier attempts included, and ran for 40 s\.$/);
  assert.equal(words({ status: "RUNNING", run_started_at: at(30) }), "It waited 30 s and has been running for 70 s.");
  assert.equal(words({ status: "QUEUED", attempt_count: 0 }), "It has been waiting for 100 s.");
  assert.equal(words({ status: "QUEUED", attempt_count: 1 }), "Submitted 100 s ago, and tried before.");
  assert.equal(words({ status: "CANCELLED", attempt_count: 0 }), "It waited 60 s and never ran.");
  assert.equal(words({}), null);
});

test("all bars share one scale, which one very long job does not stretch", () => {
  const bar = (before, run = null) => ({ before, run });
  assert.equal(barScale([]), 10);
  assert.equal(barScale([null, bar(5, 30)]), 60);
  assert.equal(barScale([...Array.from({ length: 19 }, () => bar(10, 40)), bar(500_000, 1)]), 60);
  assert.equal(barScale([bar(200_000)]), 259_200, "whole days beyond the steps");
  assert.deepEqual(barWidths(bar(15, 30), 60), { before: 25, run: 50, cut: false });
  assert.deepEqual(barWidths(bar(1000, 30), 60), { before: 50, run: 50, cut: true }, "the wait is cut, not the run");
  assert.deepEqual(barWidths(bar(0, 300), 60), { before: 0, run: 100, cut: true });
});

test("every state has a headline from the list alone, and a code brings its reason", () => {
  const told = (status, last_error_code = null) => listedTold({ status, last_error_code, attempt_count: 1, max_attempts: 3 });
  for (const status of [...JOB_STATES, "BRAND_NEW", null]) assert.doesNotMatch(told(status), /loaded|undefined|null/, String(status));
  assert.equal(told("FAILED"), "The job failed.");
  assert.equal(told("FAILED", "WORKER_LOST"), ERROR_SENTENCES.WORKER_LOST);
  assert.doesNotMatch(told("FAILED", "<b>NEW</b>"), /NEW/);
});

test("the recorded words stand beside a headline only when it leaves the reason open", () => {
  const reported = { by: "worker", code: "X", message: "m" };
  assert.equal(leavesOpen({ told: ERROR_SENTENCES.WORKFLOW_ERROR, reported }), true);
  assert.equal(leavesOpen({ told: ERROR_SENTENCES.JOB_TIMEOUT, reported }), false);
  assert.equal(leavesOpen({ told: ERROR_SENTENCES.WORKFLOW_ERROR, reported: { ...reported, message: null } }), false);
  assert.equal(leavesOpen({ told: ERROR_SENTENCES.WORKFLOW_ERROR, reported: null }), false);
});

const event = (seconds, event_type, to_status, attempt_id = null, message) => ({
  event_type,
  attempt_id,
  payload: { ...(to_status && { to_status }), ...(message && { message }) },
  created_at: at(seconds),
});
const attempt = (id, attempt_number) => ({ id, attempt_number, status: "FAILED", worker_id: null, error_code: null, started_at: null, finished_at: null });
const strip = (events, attempts, status, now = NOW) => runStrip(flightPath(events, attempts, status, now), events, status);
const kinds = (parts) => parts.map(({ kind, attempt: number, seconds }) => [kind, number, seconds]);
const retried = [
  event(0, "job.queued", "QUEUED"),
  event(20, "job.dispatched", "DISPATCHED", "a"),
  event(21, "job.started", "RUNNING", "a"),
  event(23, "job.progress", null, "a", "browser ready"),
  event(24, "job.progress", null, "a", "running workflow"),
  event(60, "job.retry_scheduled", "RETRY_PENDING", "a"),
  event(90, "job.retry_ready", "QUEUED"),
  event(95, "job.dispatched", "DISPATCHED", "b"),
  event(96, "job.started", "RUNNING", "b"),
  event(140, "job.succeeded", "SUCCEEDED", "b"),
];

test("a job with two attempts is one strip without holes", () => {
  const parts = strip(retried, [attempt("a", 1), attempt("b", 2)], "SUCCEEDED");
  assert.deepEqual(kinds(parts), [
    ["wait", null, 20], ["handoff", 1, 1], ["browser", 1, 3], ["run", 1, 36],
    ["held", null, 30], ["wait", null, 5], ["handoff", 2, 1], ["run", 2, 44],
  ]);
  assert(Math.abs(parts.reduce((sum, { width }) => sum + width, 0) - 100) < 0.001);
  assert.deepEqual(parts.map(({ end }) => end).filter(Boolean), ["bad", "good"], "each run says how it ended, once");
  assert.equal(parts.some(({ open }) => open), false);
  assert.equal(parts.at(-1).split, false, "without the worker's word the run is one part");
});

test("a run that ran out of time is marked so, also when the job is tried again, and is not a failure", () => {
  const over = [...retried.slice(0, 5), event(60, "job.timed_out", "TIMED_OUT", "a")];
  assert.equal(strip(over, [{ ...attempt("a", 1), status: "TIMED_OUT" }], "TIMED_OUT").at(-1).end, "late");
  const again = strip(retried, [{ ...attempt("a", 1), status: "TIMED_OUT" }, attempt("b", 2)], "SUCCEEDED");
  assert.deepEqual(again.map(({ end }) => end).filter(Boolean), ["late", "good"]);

  const told = (code, status) => {
    const failed = { ...attempt("a", 1), status, error_code: code, error_message: null, started_at: at(21), finished_at: at(60), outcome_unknown: false };
    const events = [...retried.slice(0, 5), event(60, "job.ended", status, "a")];
    return tellStory({ status, maxAttempts: 1, attempts: [failed], allAttempts: true, events, now: NOW, words: String }).steps.map(({ mark }) => mark);
  };
  assert(told("JOB_TIMEOUT", "TIMED_OUT").includes("late") && !told("JOB_TIMEOUT", "TIMED_OUT").includes("failed"));
  assert(told("EXECUTION_ERROR", "FAILED").includes("failed") && !told("EXECUTION_ERROR", "FAILED").includes("late"));
});

test("a strip of a job that goes on ends now, in the part that is going on", () => {
  const held = strip(retried.slice(0, 6), [attempt("a", 1)], "RETRY_PENDING", START + 80_000);
  assert.deepEqual([held.at(-1).kind, held.at(-1).seconds, held.at(-1).open], ["held", 20, true]);
  const running = strip(retried.slice(0, 5), [attempt("a", 1)], "RUNNING", START + 50_000);
  assert.deepEqual([running.at(-1).kind, running.at(-1).seconds, running.at(-1).open, running.at(-1).end], ["run", 26, true, null]);
  const waiting = strip(retried.slice(0, 1), [], "QUEUED", START + 7_000);
  assert.deepEqual(kinds(waiting), [["wait", null, 7]]);
});

test("more attempts than are drawn leave no hole either", () => {
  const events = Array.from({ length: LANE_CAP + 3 }, (_, index) => [
    event(index * 10, "job.queued", "QUEUED"),
    event(index * 10 + 5, "job.dispatched", "DISPATCHED", `a${index}`),
  ]).flat();
  const parts = strip(events, [], "QUEUED", START + 200_000);
  assert(Math.abs(parts.reduce((sum, { width }) => sum + width, 0) - 100) < 0.001);
  assert(parts.every(({ width }) => width >= 0));
});
