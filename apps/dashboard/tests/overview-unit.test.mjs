// The timeline's rows and blocks, what each browser does, and what somebody set aside. No server is started.
import assert from "node:assert/strict";
import test from "node:test";
import { ASIDE_MOST, addAside, asideKey, isAside, isAsideKey, isFromHere, readAside, tenantMark } from "../app/lib/aside.ts";
import { parseTimeline } from "../app/lib/guards.ts";
import { headline, inFront, leftOut, needsALook, nothingRan, overviewPath, parseWindow } from "../app/lib/overview.ts";
import { BLOCK_CAP, HOUR, browserTiles, clock, fleetTimeline, hourMinute, parseSpan, runKind, ticks } from "../app/lib/timeline.ts";

const NOW = Date.parse("2026-12-30T12:20:00Z");
const MIN = 60_000;
const iso = (at) => (at === null ? null : new Date(at).toISOString());
let count = 0;
/** A run from `from` to `to` minutes before now; `to` null: it goes on. */
const run = (from, to, change = {}) => ({
  job_id: `job-${String((count += 1)).padStart(6, "0")}`,
  attempt_number: 1,
  worker_id: "w",
  workflow_name: "a.b",
  job_status: "SUCCEEDED",
  status: to === null ? "RUNNING" : "SUCCEEDED",
  error_code: null,
  started_at: iso(NOW - from * MIN),
  finished_at: to === null ? null : iso(NOW - to * MIN),
  delivered_at: iso(NOW - from * MIN - 500),
  ...change,
});
const lay = (runs, { slots = 2, darkSince = null, hours = 1, now = NOW } = {}) =>
  fleetTimeline({ runs, workers: [{ id: "w", slots, darkSince }], now, hours });
const lanes = (laid) => laid.tracks.w.lanes;

test("runs that overlap get rows of their own, also more than the worker has browsers", () => {
  const laid = lay([run(50, 40), run(45, 30), run(44, 31), run(39, 20), run(10, null)]);
  assert.equal(lanes(laid).length, 3, "three at once, two browsers");
  assert.equal(lanes(laid).flatMap(({ blocks }) => blocks).length, 5);
  for (const { blocks } of lanes(laid)) {
    const sorted = [...blocks].sort((a, b) => a.start - b.start);
    for (let at = 1; at < sorted.length; at += 1) assert(sorted[at].start >= sorted[at - 1].end);
  }
  assert.equal(lanes(lay([], { slots: 4 })).length, 4, "browsers that did nothing have a row");
  assert.equal(lanes(lay([], { slots: 100 })).length, 1, "but not a hundred");
  assert.equal(lanes(lay([], { slots: 4, darkSince: NOW - HOUR })).length, 1);
});

test("no more rows are used than runs went on at once", () => {
  let seed = 5;
  const random = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
  for (let round = 0; round < 30; round += 1) {
    const runs = Array.from({ length: 60 }, () => {
      const from = random() * 58 + 1;
      return run(from, Math.max(0, from - random() * 12));
    });
    const most = Math.max(...runs.map((one) => runs.filter((other) => other.started_at <= one.started_at && other.finished_at > one.started_at).length));
    assert(lanes(lay(runs, { slots: 1 })).length <= Math.max(1, most), `round ${round}`);
  }
});

test("a run keeps its row while the hour goes on and older runs drop out", () => {
  const runs = [run(58, 51), run(57, 45), run(50, 44), run(43, 25), run(42, 21), run(24, 15), run(19, 12), run(10, 1), run(9, null)];
  const rowOf = (laid) => new Map(lanes(laid).flatMap(({ blocks }, lane) => blocks.map(({ run: one }) => [one.job_id, lane])));
  const before = rowOf(lay(runs));
  const later = NOW + 12 * MIN;
  const after = rowOf(lay(runs.filter((one) => one.finished_at === null || Date.parse(one.finished_at) >= later - HOUR), { now: later }));
  assert(after.size < before.size);
  for (const [id, lane] of after) assert.equal(lane, before.get(id), id);
});

test("clocks that differ are put right, and a run without any time is counted, not lost", () => {
  const block = (one, options) => lanes(lay([one], options)).flatMap(({ blocks }) => blocks)[0];
  const ahead = block(run(-3, null));
  assert.deepEqual([ahead.start, ahead.end, ahead.left, ahead.width], [NOW, NOW, 100, 0], "it began after now");
  const backwards = block(run(10, 12));
  assert.equal(backwards.start, backwards.end, "it ended before it began");
  const old = block(run(90, 30));
  assert.equal(old.left, 0);
  assert.equal(old.width.toFixed(3), "50.000");
  assert.equal(block(run(10, 5, { started_at: null })).start, NOW - 10 * MIN - 500, "the hand-over stands in");
  assert.equal(block(run(10, 5, { started_at: null, delivered_at: null })).start, NOW - 5 * MIN);
  const lost = lay([run(1, null, { status: "DISPATCHED", started_at: null, delivered_at: null })]);
  assert.equal(lost.untimed, 1);
  assert.equal(lost.tracks.w.untimed.length, 1, "its worker still has it");
  assert.equal(lay([run(5, 4, { worker_id: null }), run(5, 4, { worker_id: "gone" }), run(5, 4, { worker_id: "__proto__" })]).elsewhere, 3);
  assert.equal(block(run(20, null), { darkSince: NOW - 8 * MIN }).end, NOW - 8 * MIN, "nothing is known after the last word");
});

test("short runs share a block, trouble never with good runs, and what runs stands alone", () => {
  const runs = Array.from({ length: 4000 }, (_, index) =>
    run(1430 - index * 0.35, 1430 - index * 0.35 - 0.3, index % 50 === 0 ? { status: "FAILED" } : index % 77 === 0 ? { status: "TIMED_OUT" } : {}),
  );
  const laid = lay([...runs, run(3, null)], { hours: 24, slots: 1 });
  const blocks = lanes(laid).flatMap((lane) => lane.blocks);
  assert(blocks.length <= BLOCK_CAP, `${blocks.length} blocks`);
  assert.equal(laid.merged, true);
  assert.equal(blocks.reduce((sum, block) => sum + block.count, 0), 4001, "every run is in a block");
  const sum = (kinds) => blocks.filter(({ kind }) => kinds.includes(kind)).reduce((all, block) => all + block.count, 0);
  assert.equal(sum(["failed", "late"]), runs.filter(({ status }) => status !== "SUCCEEDED").length);
  assert(blocks.every(({ kind, width }) => !["failed", "late"].includes(kind) || width < 2.1), "failures far apart do not look like one long failure");
  assert.equal(blocks.filter(({ kind }) => kind === "running").length, 1);
  const allBad = lay(Array.from({ length: 5000 }, (_, at) => run((at % 1400) + 2, (at % 1400) + 1.5, { status: "FAILED" })), { hours: 24 });
  assert(lanes(allBad).flatMap((lane) => lane.blocks).length <= BLOCK_CAP, "also when everything fails");
  assert.equal(lay([run(30, 29), run(28, 27)]).merged, false, "a minute is wide enough in an hour");
});

test("a browser is free only when the API's count agrees", () => {
  const tiles = (options) => browserTiles({ track: undefined, slots: 3, active: 0, state: "takes", most: 8, ...options }).map(({ kind }) => kind);
  assert.deepEqual(tiles({}), ["free", "free", "free"]);
  assert.deepEqual(tiles({ active: 2 }), ["busy", "busy", "free"], "no timeline: the counts alone");
  assert.deepEqual(tiles({ active: null }), ["off", "off", "off"], "not known");
  assert.deepEqual(tiles({ state: "closed", active: 1 }), ["busy", "closed", "closed"]);
  assert.deepEqual(tiles({ state: "off" }), ["off", "off", "off"]);
  const { w: track } = lay([run(5, null), run(4, null)], { slots: 3 }).tracks;
  assert.deepEqual(tiles({ track, active: 3 }), ["job", "job", "busy"]);
  assert.deepEqual(tiles({ track, active: 1 }), ["job", "job", "free"]);
  assert.deepEqual(tiles({ track, slots: 0, active: 60 }), ["job", "job", ...Array(6).fill("busy")], "at most eight");
  assert.deepEqual(tiles({ track, slots: 1, active: 2 }), ["job", "job"], "more jobs than browsers");
});

test("statuses, choices, clocks and the marks of the hours", () => {
  assert.deepEqual(
    ["DISPATCHED", "RUNNING", "SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED", "LOST", "NEW", "__proto__", null].map(runKind),
    ["sent", "running", "done", "failed", "late", "cancelled", "lost", "other", "other", "other"],
  );
  assert.deepEqual(["1", "6", "24", "2", "", undefined, ["6", "24"]].map(parseSpan), [1, 6, 24, 1, 1, 1, 1]);
  assert.deepEqual(["24h", "1h", "x", undefined, ["24h"]].map(parseWindow), ["24h", "1h", "1h", "1h", "1h"]);
  assert.equal(overviewPath({}), "/");
  assert.equal(overviewPath({ ended: "24h", span: 6, all: true }), "/?ended=24h&span=6&needs=all");
  assert.deepEqual([0, 21.9, 95, 3725, -4].map(clock), ["0:00", "0:21", "1:35", "1:02:05", "0:00"]);
  assert.equal(hourMinute(NOW), "12:20");
  assert.deepEqual(ticks(NOW, 1).map(({ text }) => text), ["11:20", "11:30", "11:40", "11:50", "12:00", "12:10"]);
  assert.equal(ticks(NOW, 24).length, 11, "12:00 is so near to now that its label would be cut off");
});

test("parseTimeline needs its own time and a job for each run, and copies only known fields", () => {
  const item = { ...run(5, 4), secret: "x" };
  const good = { as_of: iso(NOW), since: iso(NOW - HOUR), truncated: false, items: [item] };
  const { secret, ...known } = item;
  assert.equal(secret, "x");
  assert.deepEqual(parseTimeline(good), { as_of: NOW, truncated: false, items: [known] });
  const odd = parseTimeline({ ...good, items: [{ job_id: "j", started_at: "yesterday", status: { a: 1 } }] }).items[0];
  assert.deepEqual([odd.started_at, odd.status, odd.worker_id], [null, null, null]);
  for (const bad of [null, [], {}, { ...good, as_of: "soon" }, { ...good, truncated: undefined }, { ...good, items: {} }, { ...good, items: [{}] }, { ...good, items: [null] }]) {
    assert.equal(parseTimeline(bad), undefined, JSON.stringify(bad));
  }
});

test("an empty timeline says so, and only when that is known", () => {
  const said = (change) => nothingRan({ workers: 2, rows: 2, runs: 0, hours: 1, ...change });
  assert.equal(said({}), "No job ran in the last hour.");
  assert.equal(said({ hours: 24, rows: 0 }), "No job ran in the last 24 hours.");
  assert.match(said({ workers: 0, rows: 0 }), /^No worker, so no run\./);
  assert.equal(said({ runs: null }), null);
  assert.equal(said({ runs: 3 }), null);
  assert.equal(said({ runs: 3, rows: 0 }), "The runs of this time cannot be drawn here.");
});

const ID = "00000000-0000-4000-8000-000000000001";

test("the most serious comes first, and each trouble has a name that changes when it is new", () => {
  const worker = (change) => ({ id: ID, name: "w", href: "/", status: "ONLINE", silent: true, seen: "4 min ago", beat: NOW - 4 * MIN, active_jobs: 0, ...change });
  const looks = (change = {}) =>
    needsALook({
      workers: [worker()],
      online: false,
      waiting: 2,
      lastHour: { succeeded: 0, failed: 5, timed_out: 0, cancelled: 0 },
      sessions: [{ id: ID, name: "s", status: "needs_reset", restore_failed_at: iso(NOW - HOUR) }, { id: ID, name: "t", status: "available", restore_failed_at: iso(NOW) }],
      tenant: tenantMark([ID]),
      now: NOW,
      ago: () => "1 h ago",
      ...change,
    });
  const key = ({ trouble }) => asideKey(trouble);
  assert.deepEqual(looks().map(({ kind, tone }) => `${kind} ${tone}`), ["jobs bad", "failures bad", "worker warn", "session warn"], "red before amber");
  const names = looks().map(key);
  assert.equal(new Set(names).size, 4);
  assert(names.every(isAsideKey));
  assert.deepEqual(looks({ now: NOW + MIN }).map(key), names, "the same trouble a minute later");
  const next = looks({ now: NOW + HOUR }).map(key);
  assert.deepEqual(names.map((name, at) => name === next[at]), [false, false, true, true], "those without a time of their own: by the hour");
  assert.notEqual(key(looks({ workers: [worker({ beat: NOW })] })[2]), names[2], "quiet once more");
  assert.equal(key(looks({ workers: [worker({ beat: null })] })[2]), null, "it cannot be named, so it cannot be hidden");
  assert.equal(asideKey({ kind: "w", id: "not-a-uuid", since: NOW, size: null }), null);

  assert.deepEqual(looks({ workers: [worker({ silent: false, status: "ERROR" })] }).map(({ tone }) => tone), ["bad", "bad", "bad", "warn"], "an error is red");
  const ended = (failed, timed_out) => looks({ lastHour: { succeeded: 0, failed, timed_out, cancelled: 0 } }).find(({ kind }) => kind === "failures").tone;
  assert.deepEqual([ended(0, 5), ended(1, 4)], ["warn", "bad"], "only timed out is amber");
  const [none, failures, quiet, login] = looks().map(({ back }) => back);
  for (const said of [none, failures]) assert.match(said, /at the next full hour \(UTC\).*or earlier when there are clearly more jobs/);
  assert.match(quiet, /goes quiet once more/);
  assert.match(login, /cannot open the login once more/);
  assert.doesNotMatch(looks({ waiting: null })[0].back, /earlier/, "how many wait is not known");
});

const seen = { workers: [], online: true, waiting: 0, lastHour: null, sessions: [], tenant: tenantMark([ID]), now: NOW, ago: () => null };
const failing = (failed, change = {}) => needsALook({ ...seen, lastHour: { succeeded: 0, failed, timed_out: 0, cancelled: 0 }, ...change })[0].trouble;
const waiting = (count, change = {}) => needsALook({ ...seen, online: false, waiting: count, ...change })[0].trouble;

test("a trouble that is clearly larger is shown again, a small change is not", () => {
  const three = [asideKey(failing(3))];
  assert.deepEqual([3, 4, 5, 6, 900].map((count) => isAside(three, failing(count))), [true, true, true, false, false]);
  const many = [asideKey(failing(900))];
  assert.deepEqual([3, 899, 1799, 1800].map((count) => isAside(many, failing(count))), [true, true, true, false], "it may shrink and grow back");
  assert.equal(isAside([...three, ...many], failing(1000)), true, "set aside once more at 900");
  const one = [asideKey(waiting(1))];
  assert.deepEqual([1, 2, 3, 4, 50].map((count) => isAside(one, waiting(count))), [true, true, true, false, false]);
  const unknown = [asideKey(waiting(null))];
  assert.deepEqual([isAside(one, waiting(null)), isAside(unknown, waiting(9)), isAside(unknown, waiting(null))], [false, false, true], "a size that is not known");
  assert.equal(isAside(three, failing(3, { now: NOW + HOUR })), false, "the next full hour");
  assert.equal(isAside(three, waiting(3)), false, "another kind");
});

test("time-outs that were set aside do not hide jobs that failed since", () => {
  const ended = (failed, timed_out) => failing(0, { lastHour: { succeeded: 0, failed, timed_out, cancelled: 0 } });
  const timeouts = [asideKey(ended(0, 10))];
  assert.equal(isAside(timeouts, ended(0, 12)), true);
  for (const [failed, late] of [[1, 9], [9, 10], [10, 0]]) assert.equal(isAside(timeouts, ended(failed, late)), false, `${failed} failed`);
});

test("what one tenant set aside hides nothing of another tenant", () => {
  const other = tenantMark(["00000000-0000-4000-8000-000000000002"]);
  for (const trouble of [failing, waiting]) {
    const key = asideKey(trouble(5));
    assert.equal(isAside([key], trouble(5)), true);
    assert.equal(isAside([key], trouble(5, { tenant: other })), false);
    assert.equal(asideKey(trouble(5, { tenant: null })), null, "a tenant that cannot be told apart: it cannot be hidden");
  }
  assert.match(other, /^[0-9a-f]{12}$/);
  assert.equal(tenantMark([undefined, null, "", ID, "later"]), tenantMark([ID]));
  assert.equal(tenantMark([]), null);
});

const look = (kind, n = 1) => ({
  kind: { w: "worker", e: "worker", o: "jobs", f: "failures", s: "session" }[kind],
  trouble: { kind, id: String(n), since: 1, size: null },
});
const named = (looks) => looks.map(({ trouble }) => `${trouble.kind}${trouble.id}`);

test("every kind of trouble is among the first four before one repeats, in the order of the rest", () => {
  const four = [1, 2, 3, 4].map((n) => look("e", n));
  assert.deepEqual(named(inFront([...four, look("f"), look("s")])), ["e1", "e2", "f1", "s1", "e3", "e4"]);
  assert.deepEqual(named(inFront([look("o"), ...four, look("f"), look("w"), look("s")])), ["o1", "e1", "f1", "w1", "e2", "e3", "e4", "s1"], "five kinds: the most serious");
  const few = [look("w", 1), look("w", 2), look("w", 3), look("s")];
  assert.deepEqual(inFront(few), few, "all of them fit");
  assert.deepEqual(inFront([]), []);
});

test("what is left out is said by what it is, with the page that has it", () => {
  assert.deepEqual(leftOut([look("w", 1), look("e", 2), look("s")]), [
    { href: "/workers", text: "2 more workers" },
    { href: "/sessions", text: "1 more saved login" },
  ]);
  assert.deepEqual(leftOut([]), []);
});

test("the heading never hides that something was set aside", () => {
  assert.equal(headline(0, true, 2), "2 things are set aside");
  assert.equal(headline(1, true, 1), "1 other thing needs you");
  assert.equal(headline(3, false, 1), "At least 3 other things need you");
  assert.equal(headline(0, false, 1), "1 thing is set aside");
});

test("the cookie keeps the newest keys only, and drops what is not one", () => {
  const key = (n) => asideKey({ kind: "w", id: ID, since: NOW + n, size: null });
  assert.deepEqual(readAside(undefined), []);
  assert.deepEqual(readAside(`junk~${key(1)}~<b>~${key(1)}~${key(2)}`), [key(1), key(2)]);
  assert.deepEqual(readAside("x".repeat(5000)), []);
  const old = [`w.${ID}.${NOW.toString(36)}`, "f..abcde", "o..abcde", `e.${ID}.abcde`];
  assert.deepEqual(readAside([...old, key(1)].join("~")), [key(1)], "keys of the old form name nothing");
  const longest = (n) => `w.${ID}.zzzzzzzz${String(n).padStart(2, "0")}.zzzzzzz`;
  let full;
  for (let n = 0; n < 60; n += 1) full = addAside(full, longest(n));
  assert.equal(readAside(full).length, ASIDE_MOST);
  assert(full.length < 4000, `${full.length} bytes with the longest keys`);
  let cookie;
  for (let n = 0; n < 100; n += 1) cookie = addAside(cookie, key(n));
  assert.equal(readAside(cookie).length, ASIDE_MOST);
  assert.equal(readAside(cookie).at(-1), key(99));
  assert(cookie.length < 4000, `${cookie.length} bytes`);
  assert.doesNotMatch(cookie, /[;,\s"\\]/);
  for (const bad of ["", "w", `w.${ID}`, `w.${ID}.`, `w.${ID}.a`, `w.${ID}..`, "w..a.", `W.${ID}.a.`, `w.${ID}.a.b;c`, `w.${ID}.a.\n`, `w.${ID}.a.zzzzzzzz`, null, 3]) assert.equal(isAsideKey(bad), false, String(bad));
});

test("without login the form must come from the host that was asked, or from the address in the settings", () => {
  assert.equal(isFromHere("http://127.0.0.1:3000", "127.0.0.1:3000", undefined), true);
  assert.equal(isFromHere("https://fleet.example", "fleet.example", undefined), true);
  assert.equal(isFromHere("https://fleet.example", "127.0.0.1:3000", "https://fleet.example/"), true, "behind a proxy");
  for (const origin of [null, "null", "", "http://127.0.0.1:4000", "http://evil.example", "http://127.0.0.1:3000/", "file://", "http://127.0.0.1:3000@evil.example"]) {
    assert.equal(isFromHere(origin, "127.0.0.1:3000", undefined), false, String(origin));
  }
  assert.equal(isFromHere("http://evil.example", null, undefined), false);
});

const jobLooks = (change) => needsALook({ ...seen, ...change });
const stuck = (reasons, readOnly = null) => ({ reasons: reasons.map(([reason, count]) => ({ reason, count })), readOnly });

test("jobs no worker can run are one entry for each reason, in plain words, with the next step", () => {
  const looks = jobLooks({
    waiting: 1500,
    queue: stuck([["WORKFLOW_NOT_ADVERTISED", 1000], ["NO_FREE_CAPACITY", 400], ["TENANT_LIMIT_REACHED", 50], ["POOL_LIMIT_REACHED", 9], ["SESSION_IN_USE", 8], ["WORKFLOW_DISABLED", 1], ["BRAND_NEW", 2], [null, 30]]),
  });
  assert.deepEqual(looks.map(({ what, tone, href }) => [what, tone, href]), [
    ["No worker can run 1,000 queued jobs: none has their workflow", "bad", "/workers"],
    ["No worker can run 1 queued job: its workflow is turned off", "bad", "/workflows"],
  ]);
  assert.match(looks[0].detail, /30 more queued jobs have not been checked yet/);
  assert.doesNotMatch(looks[1].detail, /checked yet/, "said once");
  for (const { detail } of looks) assert.doesNotMatch(detail, /[A-Z]{2,}_/);
  const names = looks.map(({ trouble }) => asideKey(trouble));
  assert(names.every(isAsideKey) && new Set(names).size === 2, "each can be set aside on its own");
  for (const reason of ["NO_COMPATIBLE_WORKER", "WORKFLOW_CHECKSUM_MISMATCH", "SECRET_NOT_AVAILABLE", "REQUIREMENTS_UNSUPPORTED", "NO_WORKER_ONLINE"]) {
    assert.equal(jobLooks({ waiting: 2, queue: stuck([[reason, 2]]) }).length, 1, reason);
  }
  assert.deepEqual(jobLooks({ waiting: 2, online: false, queue: stuck([["NO_WORKER_ONLINE", 2]]) }).map(({ what }) => what), ["2 jobs wait, and no worker is online"], "said once");
});

test("when only part of the queue was read, the entry says so and claims no exact number", () => {
  const [look] = jobLooks({ waiting: null, queue: stuck([["NO_COMPATIBLE_WORKER", 6]], 6) });
  assert.equal(look.what, "No worker can run at least 6 queued jobs: none fits what they ask for");
  assert.match(look.detail, /Only the 6 oldest queued jobs were read\./);
  assert.equal(look.trouble.size, null);
});

test("many reasons do not push another kind of trouble out of the first four", () => {
  const reasons = ["NO_COMPATIBLE_WORKER", "WORKFLOW_NOT_ADVERTISED", "WORKFLOW_CHECKSUM_MISMATCH", "SECRET_NOT_AVAILABLE", "WORKFLOW_DISABLED"].map((reason) => [reason, 1]);
  const looks = jobLooks({ waiting: 5, queue: stuck(reasons), sessions: [{ id: ID, name: "s", status: "needs_reset", restore_failed_at: null }] });
  assert(inFront(looks).slice(0, 4).some(({ kind }) => kind === "session"));
});

test("a fleet with no worker online needs somebody although nothing waits, and can be set aside until it stops again", () => {
  const off = (beat, change = {}) => ({ id: ID, name: "w", href: "/", status: "OFFLINE", silent: false, seen: "1 h ago", beat, stale: true, active_jobs: 0, ...change });
  const look = (change) => jobLooks({ online: false, workers: [off(NOW - HOUR)], ...change });
  const [entry] = look();
  assert.deepEqual([entry.what, entry.tone, entry.href], ["No worker is online", "warn", "/workers"]);
  const key = asideKey(entry.trouble);
  assert.equal(isAside([key], look({ now: NOW + 3 * HOUR })[0].trouble), true, "stopped on purpose: it stays aside");
  assert.equal(isAside([key], look({ workers: [off(NOW - MIN)] })[0].trouble), false, "it came back and went again");
  const draining = look({ workers: [off(NOW, { status: "DRAINING", stale: false })] })[0].trouble;
  assert.equal(draining.since, Math.floor(NOW / HOUR), "one that still beats: by the hour");
  assert.equal(isAside([key], waiting(3, { workers: [off(NOW - HOUR)] })), false, "jobs that arrive are another trouble");
  assert.deepEqual(look({ workers: [] }), [], "nothing registered: the page says how to add one");
  assert.deepEqual(look({ online: null }), [], "not every worker is known");
  assert.deepEqual(look({ online: true }), []);
});
