// The sentences about the fleet and a pool, and how many jobs a worker may hold. No server.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { fleetSay, poolSay, slotsOf } from "../app/lib/fleet-say.ts";
import { inPool } from "../app/lib/pools.ts";
import { emptyBrowser } from "../app/lib/worker-words.ts";

test("a worker has the slots the scheduler gives it", () => {
  const slots = (max_concurrency, offered) => slotsOf({ max_concurrency, capabilities: { max_concurrency: offered } });
  assert.equal(slots(4, undefined), 4);
  assert.equal(slots(4, 2), 2, "it offers less than it was registered for");
  assert.equal(slots(4, 9), 4);
  assert.equal(slots(500, 500), 100);
  for (const odd of [0, -1, 1.5, "2", true, null]) assert.equal(slots(4, odd), 4, String(odd));
  assert.equal(slots(null, 2), null, "the API did not say");
  const source = readFileSync(new URL("../../api/browserfleet_api/scheduler/capacity.py", import.meta.url), "utf8");
  assert.match(source, /^MAX_WORKER_CONCURRENCY = 100$/m);
});

test("the sentence about the fleet counts who answers, and only their jobs", () => {
  const up = (active) => ({ answers: true, active });
  const down = (active) => ({ answers: false, active });
  assert.equal(fleetSay([], false), "");
  assert.equal(fleetSay([up(0)], false), "The only worker answers. It has no job now.");
  assert.equal(fleetSay([down(1)], false), "The only worker does not answer.");
  assert.equal(fleetSay([up(2), up(1)], false), "All 2 answer. They have 3 jobs now.");
  assert.equal(fleetSay([up(1), down(5), down(0)], false), "1 of 3 answers. It has 1 job now.");
  assert.equal(fleetSay([down(1), down(0)], false), "None of the 2 answers.");
  assert.equal(fleetSay([up(1), up(null)], false), "All 2 answer.", "an unknown count is not left out of a sum");
  assert.equal(fleetSay([up(1), up(1)], true), "Only the first 2 are shown. 2 of them answer. They have 2 jobs now.");
});

test("how full a pool is follows from its workers and its limit, or is not said", () => {
  const open = (slots, active) => ({ open: true, slots, active });
  const away = (slots, active) => ({ open: false, slots, active });
  const say = (limit, workers) => poolSay(limit, workers, false);
  assert.deepEqual(say(4, []), { text: "Empty. Jobs that ask for it wait.", trouble: false });
  assert.deepEqual(say(4, [away(2, 0)]), { text: "Its only worker takes no jobs now.", trouble: true });
  assert.deepEqual(say(4, [away(2, 0), away(2, 0)]), { text: "None of its 2 workers takes jobs now.", trouble: true });
  assert.equal(say(9, [open(4, 1), away(4, 0)]).text, "3 browsers free.", "those of a worker that is away are not");
  assert.equal(say(9, [open(2, 1)]).text, "1 browser free.");
  assert.equal(say(9, [open(2, 2)]).text, "Full. All its browsers are busy.");
  assert.equal(say(3, [open(4, 1), away(2, 2)]).text, "Full. It has as many jobs as it may.", "every worker counts towards the limit");
  assert.equal(say(3, [open(4, 2)]).text, "Its limit leaves room for 1 more job.");
  assert.equal(say(5, [open(8, 2)]).text, "Its limit leaves room for 3 more jobs.");
  for (const [limit, workers] of [[null, [open(4, 1)]], [4, [open(4, null)]], [4, [open(null, 1)]]]) assert.equal(say(limit, workers), null);
  assert.equal(poolSay(4, [open(4, 1)], true), null, "the list of workers was cut short");
});

test("a browser without a job is free only if the worker answers and the scheduler would use it", () => {
  const up = { open: true, answers: true, silent: false };
  const word = (view, placement) => {
    const { free, word: said } = emptyBrowser({ ...up, ...view }, placement);
    assert.equal(free, said === "Free", "the look and the word say the same");
    return said;
  };
  const can = { can_take_jobs: true, reason: null, job_limit: 2 };
  const cannot = (reason) => ({ can_take_jobs: false, reason, job_limit: 2 });
  assert.equal(word({}, can), "Free");
  const words = {
    DISABLED: "Cannot take jobs",
    DRAINING: "Takes no new job",
    ERROR: "Cannot take jobs",
    NOT_CONNECTED: "Not connected",
    UNSUPPORTED_VERSION: "Cannot take jobs",
    OFFERS_NOTHING: "Cannot take jobs",
    FULL: "Takes no job right now",
    POOL_FULL: "Takes no job right now",
    TENANT_LIMIT_REACHED: "Takes no job right now",
    BRAND_NEW_REASON: "Cannot take jobs",
  };
  for (const [reason, said] of Object.entries(words)) assert.equal(word({}, cannot(reason)), said, reason);
  assert.equal(word({}, cannot(null)), "Cannot take jobs");
  // A worker that is not heard from has no free browser, whatever the API said a moment ago.
  for (const placement of [null, can, cannot("NOT_CONNECTED")]) {
    assert.equal(word({ open: false, answers: false, silent: true }, placement), "No signal");
    assert.equal(word({ open: false, answers: false }, placement), "Off");
  }
  // An older API sends no answer: the status decides, as before.
  assert.equal(word({}, null), "Free");
  assert.equal(word({ open: false }, null), "Takes no new job");
});

test("a worker belongs to its pool whatever the case of the id", () => {
  const all = [{ p: "AB " }, { p: "ab" }, { p: null }, { p: "cd" }];
  assert.equal(inPool(all, "Ab", ({ p }) => p).length, 2);
});
