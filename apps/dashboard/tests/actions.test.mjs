// The buttons that change a worker: their words and rules from the sources, and the dashboard's own route against an
// API that follows login-contract.json. What the buttons do in a browser (focus, Escape, a refresh under an open
// question) needs a browser and is not covered here.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { after, before, beforeEach, describe, test } from "node:test";
import { NOT_KNOWN, createSender, movedOn, readAnswer } from "../app/lib/actions.ts";
import { WORKER_DONE, changedMeanwhile, parseWorkerChange, workerOffers, workerReach, workerState } from "../app/lib/worker-actions.ts";
import { WORKER_STATUSES } from "../app/lib/types.ts";
import { startDashboard } from "./support/dashboard.mjs";
import { API_KEY, MISSING_ID, WORKER_ID, defaultHandler, startFakeApi, worker } from "./support/fake-api.mjs";
import { ask, askWhenUp } from "./support/hosts.mjs";
import { testid, visibleText } from "./support/html.mjs";
import { ROLE_SCOPES, contract, openBrowser, startLoginApi } from "./support/login-api.mjs";

const TIMEOUT = { timeout: 180_000 };
const PATH = `/actions/workers/${WORKER_ID}`;
const API_PATH = `/api/v1/workers/${WORKER_ID}`;
const offered = (status, active_jobs = 1, reach = "connected", features = ["job.cancel"]) =>
  workerOffers({ id: WORKER_ID, status, active_jobs, capabilities: features === null ? {} : { features } }, reach);
const ids = (offers) => offers.map(({ id }) => id);

test("each status offers its own actions, and an unknown one none", () => {
  const expected = { DRAINING: ["resume", "disable"], DISABLED: ["enable"] };
  for (const status of WORKER_STATUSES) assert.deepEqual(ids(offered(status)), expected[status] ?? ["drain", "disable"], status);
  for (const status of [null, "", "BRAND_NEW", "toString"]) assert.deepEqual(offered(status), [], String(status));
});

test("the question says what happens to the jobs, and offers to wait for them", () => {
  const [drain, disable] = offered("BUSY", 2);
  assert.match(drain.told.join(" "), /^2 jobs assigned to it\. What has begun goes on to its end\. It stays like this, also after a restart/);
  assert.match(disable.told[0], /^2 jobs assigned to it\. The worker is told to stop at once, possibly in the middle of a step/);
  assert.match(disable.told.at(-1), /cannot connect until somebody enables it/);
  assert.equal(disable.bad, true);
  assert.equal(disable.instead.id, "drain");
  assert.match(offered("BUSY", 1)[1].told[0], /^1 job assigned to it\. .* it may run on to its end/);
  assert.match(offered("BUSY", null)[1].told[0], /^Jobs may be assigned to it\. The worker is told to stop/);
  assert.equal(offered("ONLINE", 0)[1].told[0], "It has no job now.");
  assert.equal(offered("ONLINE", 0)[1].instead, null);
  assert.equal(offered("DRAINING", 2)[1].instead, null, "it waits for them already");
  assert.deepEqual(disable.body, { action: "disable", state: "open", jobs: 2 });
  assert.equal(disable.path, PATH);
});

test("whether an order reaches the worker follows from its status, lease and heartbeat", () => {
  const fresh = { valid: true, stale: false };
  const old = { valid: true, stale: true };
  const lease_expires_at = "2026-12-26T10:00:00Z";
  for (const [status, lease, beat, expected] of [
    ["ONLINE", lease_expires_at, fresh, "connected"],
    ["DRAINING", lease_expires_at, fresh, "connected"],
    ["BUSY", lease_expires_at, old, "quiet"],
    ["ONLINE", lease_expires_at, { valid: false, stale: false }, "quiet"],
    ["OFFLINE", lease_expires_at, fresh, "offline"],
    ["DISABLED", lease_expires_at, fresh, "offline"],
    ["DRAINING", null, old, "offline"],
    ["DRAINING", null, fresh, "offline"],
  ]) {
    assert.equal(workerReach({ status, lease_expires_at: lease }, beat), expected, `${status} ${lease} ${JSON.stringify(beat)}`);
  }
});

test("only a worker that hears the order and knows it is said to stop its jobs", () => {
  const disable = (reach, jobs, features) => offered("BUSY", jobs, reach, features)[1].told.join(" ");
  assert.match(disable("offline", 2), /nothing can be stopped from here: if its program still runs, they may run on to their end/);
  assert.match(disable("quiet", 2), /not been heard from for a while and may not get the order to stop: then they may run on/);
  for (const features of [undefined, [], ["drain"], "job.cancel"]) {
    assert.match(disable("connected", 1, features ?? null), /does not say that it can stop a job when told to, so it may run on to its end/);
  }
  for (const reach of ["offline", "quiet"]) {
    assert.doesNotMatch(disable(reach, 2), /is told to stop at once/);
    // The count is 0 as soon as the lease ran out, whatever the program still does.
    assert.match(disable(reach, 0), /^The server counts no job for it now\. If its program still runs, it may be finishing one/);
    assert.doesNotMatch(disable(reach, 0), /It has no job now/);
    assert.match(offered("BUSY", 2, reach)[0].told[0], /Draining stops none of them/);
    assert.match(offered("DRAINING", 2, reach)[0].told[0], /start it on its machine/);
  }
  for (const reach of ["connected", "quiet", "offline"]) {
    assert.match(disable(reach, 1), /ends as failed when the server gives it up.*perhaps while the first run still goes on/);
  }
});

test("a question is called outdated only when the page knows better", () => {
  const [drain, disable] = offered("ONLINE", 1);
  assert.equal(movedOn(disable, null), false, "the worker or the person could not be read");
  assert.equal(movedOn(disable, offered("BUSY", 3)), false);
  assert.equal(movedOn(drain, offered("DRAINING", 1)), true);
  assert.equal(movedOn(disable, offered("DRAINING", 1)), true, "offered still, but of another state");
  assert.equal(movedOn(disable, []), true, "nothing is allowed any more");
});

test("the answer that stays on the page tells what was done, not what is so", () => {
  for (const words of Object.values(WORKER_DONE)) {
    assert.match(words, /^Done: you (?:set|let|disabled) the worker/);
    assert.doesNotMatch(words, /\b(?:is|gets|now|may)\b/);
  }
});

test("the fake API gives a role what the real one does", () => {
  const source = readFileSync(new URL("../../api/browserfleet_api/scopes.py", import.meta.url), "utf8");
  const scopesOf = (name) => {
    const [, inside] = new RegExp(`^${name} = \\(([^)]*)\\)`, "m").exec(source);
    return [...inside.matchAll(/\*(_[A-Z]+)|"([a-z:]+)"/g)].flatMap(([, other, scope]) => (other ? scopesOf(other) : [scope]));
  };
  for (const [role, scopes] of Object.entries(ROLE_SCOPES)) {
    const [, name] = new RegExp(`^    "${role}": (_[A-Z]+),`, "m").exec(source);
    assert.deepEqual(scopes, scopesOf(name), role);
  }
});

test("only the three known fields with known values are a change", () => {
  const change = { action: "drain", state: "open", jobs: 1 };
  assert.deepEqual(parseWorkerChange(change), change);
  assert.deepEqual(parseWorkerChange({ ...change, jobs: null }), { ...change, jobs: null });
  for (const wrong of [
    null, [], "drain", {}, { action: "drain" }, { ...change, more: 1 }, { ...change, action: "toString" }, { ...change, action: 1 },
    { ...change, state: "constructor" }, { ...change, state: "ONLINE" }, { ...change, jobs: -1 }, { ...change, jobs: 1.5 }, { ...change, jobs: "1" },
  ]) {
    assert.equal(parseWorkerChange(wrong), undefined, JSON.stringify(wrong));
  }
});

test("a worker that is not as it was seen is left alone", () => {
  const change = (action, state, jobs = 1) => ({ action, state, jobs });
  assert.equal(changedMeanwhile(change("drain", "open"), { state: "open", jobs: 9 }), null, "a drain breaks nothing off");
  assert.equal(changedMeanwhile(change("resume", "draining"), { state: "disabled", jobs: 0 }), "When you confirmed, the worker was disabled. Nothing was changed.");
  assert.match(changedMeanwhile(change("enable", "open"), { state: "open", jobs: 0 }), /Nothing was changed/, "enabling a healthy worker cuts its connection");
  assert.match(changedMeanwhile(change("disable", "open", 1), { state: "open", jobs: 2 }), /the worker had 2 jobs, more than the question said/);
  assert.equal(changedMeanwhile(change("disable", "open", 2), { state: "open", jobs: 1 }), null, "fewer is what was agreed to");
  assert.equal(workerState("OFFLINE"), "open");
});

test("two clicks send one request, and what is not the dashboard's own answer is not known", async () => {
  const [drain] = offered("ONLINE");
  const sent = [];
  let finish;
  const send = createSender((path, init) => {
    sent.push([path, init]);
    return new Promise((resolve) => (finish = resolve));
  });
  const first = send(drain);
  assert.equal(send(drain), null);
  finish({ json: async () => ({ outcome: "done", message: "ok", extra: 1 }) });
  assert.deepEqual(await first, { outcome: "done", message: "ok" });
  assert.equal(sent.length, 1);
  assert.equal(sent[0][0], PATH);
  assert.deepEqual([sent[0][1].method, sent[0][1].headers, sent[0][1].redirect], ["POST", { "Content-Type": "application/json" }, "error"]);
  assert.notEqual(send(drain), null, "after the answer another one can go");

  for (const answer of [null, "x", {}, { outcome: "toString", message: "" }, { outcome: "done", message: 1 }]) {
    assert.deepEqual(await createSender(async () => ({ json: async () => answer }))(drain), NOT_KNOWN);
  }
  const broken = createSender(async () => Promise.reject(new Error("no network")));
  assert.deepEqual(await broken(drain), NOT_KNOWN);
  assert.deepEqual(await broken(drain), NOT_KNOWN, "a failure does not block the button");
  for (const login of ["https://evil.example/login", "//evil.example", "/loginx", "javascript:alert(1)", 1]) {
    assert.equal("login" in readAnswer({ outcome: "ended", message: "m", login }), false, String(login));
  }
});

describe("the route, with login", TIMEOUT, () => {
  let api;
  let dashboard;
  let browser;
  const worker1 = () => api.state.tenants.acme.handler.data.workers[0];
  const press = (change, { headers, ...options } = {}, path = PATH) =>
    browser.post(path, {
      dest: "empty",
      body: typeof change === "string" ? change : JSON.stringify(change),
      headers: { "Content-Type": "application/json", "Sec-Fetch-Site": "same-origin", ...headers },
      ...options,
    });
  const drain = { action: "drain", state: "open", jobs: 1 };
  const changes = () => api.state.requests.filter(({ method, path }) => method === "POST" && path.startsWith("/api/v1/workers/"));
  const reads = () => api.calls("GET", API_PATH);

  before(async () => {
    api = await startLoginApi();
    dashboard = await startDashboard((base) => ({
      BROWSERFLEET_DASHBOARD_AUTH: "oidc",
      BROWSERFLEET_DASHBOARD_URL: base,
      BROWSERFLEET_DASHBOARD_API_URL: api.url,
    }));
    await askWhenUp(dashboard, "/login", {});
  });
  beforeEach(async () => {
    api.state.fail = {};
    api.state.violations = [];
    for (const { handler } of Object.values(api.state.tenants)) handler.data.workers = [worker()];
    browser = openBrowser(ask, dashboard.base, dashboard.base);
    await browser.logIn("ada");
    api.state.requests = [];
  });
  after(async () => {
    await dashboard?.stop();
    await api?.close();
  });

  test("an operator gets the buttons, a viewer gets one line instead", async () => {
    const { body } = await browser.get(`/workers/${WORKER_ID}`);
    assert.match(body, /<button[^>]*data-action="drain"/);
    assert.match(body, /<button[^>]*data-action="disable"/);
    assert.doesNotMatch(body, /data-action="(enable|resume)"/);
    assert.equal(testid(body, "look-only"), undefined);
    assert.equal(body.includes(browser.jar.get("bf_session").value), false);

    browser = openBrowser(ask, dashboard.base, dashboard.base);
    await browser.logIn("bob");
    const seen = await browser.get(`/workers/${WORKER_ID}`);
    assert.doesNotMatch(seen.body, /data-action=/);
    assert.equal(testid(seen.body, "look-only"), "Your role (viewer) can look, not change.");
  });

  test("where the answer stands stays when the worker cannot be read, and goes with a worker that is not here", async () => {
    // The browser keeps what stands in it as long as the element and its key are the same. That it does is React's part.
    const place = async (id = WORKER_ID) => {
      const shown = await browser.get(`/workers/${id}`);
      const tree = await browser.get(`/workers/${id}`, { dest: "empty", headers: { RSC: "1" } });
      const [, key] = /\["\$","\$L[0-9a-f]+","([0-9a-f-]{36})",\{"offers":/.exec(tree.body) ?? [];
      return { ...shown, place: shown.body.includes('<div class="actions" tabindex="-1">'), key };
    };
    const good = await place();
    assert.deepEqual([good.place, good.key], [true, WORKER_ID]);

    api.state.fail.data = (url) => (url.pathname === API_PATH ? { status: 500, body: {} } : undefined);
    const unread = await place();
    assert.deepEqual([unread.place, unread.key], [true, WORKER_ID]);
    assert.match(unread.body, /data-testid="problem-kind"/);
    assert.doesNotMatch(unread.body, /data-action=|data-testid="look-only"/);

    api.state.fail = { session: () => ({ status: 500, body: {} }) };
    const nobody = await place();
    assert.deepEqual([nobody.place, nobody.key], [true, WORKER_ID]);
    assert.doesNotMatch(nobody.body, /data-action=|data-testid="look-only"/, "it is not known what the person may do");

    api.state.fail = {};
    api.state.tenants.acme.handler.data.workers = [];
    const gone = await place();
    assert.deepEqual([gone.place, gone.key], [false, undefined]);
    assert.match(visibleText(gone.body), /Not found/);

    api.state.tenants.acme.handler.data.workers = [worker({ id: MISSING_ID })];
    assert.equal((await place(MISSING_ID)).key, MISSING_ID, "another worker is another place");

    api.state.sessions.clear();
    const ended = await place();
    assert.deepEqual([ended.place, ended.key], [true, WORKER_ID]);
  });

  test("a confirmed change reaches the API once, with the person's session", async () => {
    const session = browser.jar.get("bf_session").value;
    for (const [change, call, status, words] of [
      [drain, "drain", "DRAINING", /no new jobs/],
      [{ action: "resume", state: "draining", jobs: 1 }, "enable", "OFFLINE", /get jobs again/],
      [{ action: "disable", state: "open", jobs: 1 }, "disable", "DISABLED", /you disabled the worker/],
      [{ action: "enable", state: "disabled", jobs: 1 }, "enable", "OFFLINE", /connect again/],
    ]) {
      api.state.requests = [];
      const { status: code, body, headers } = await press(change);
      assert.equal(code, 200, body);
      assert.equal(headers["cache-control"], "no-store");
      assert.match(JSON.parse(body).message, words);
      assert.equal(JSON.parse(body).outcome, "done");
      assert.deepEqual(changes().map(({ path, authorization }) => [path, authorization]), [[`${API_PATH}/${call}`, `Bearer ${session}`]]);
      assert.equal(worker1().status, status);
      assert.equal(body.includes(session), false);
    }
    assert.deepEqual(api.state.violations, []);
    assert.equal(dashboard.output().includes(session), false, "the session is in no log line");
  });

  test("the same change sent twice happens once, and the second is told what is so now", async () => {
    await press(drain);
    const again = await press(drain);
    assert.equal(again.status, 409);
    assert.deepEqual(JSON.parse(again.body), { outcome: "changed", message: "When you confirmed, the worker was draining. Nothing was changed." });
    assert.equal(changes().length, 1);
  });

  test("a disable that somebody else made meanwhile is not lifted", async () => {
    worker1().status = "DISABLED";
    const { body } = await press({ action: "resume", state: "draining", jobs: 1 });
    assert.match(JSON.parse(body).message, /the worker was disabled/);
    assert.equal(changes().length, 0);
    assert.equal(worker1().status, "DISABLED");
  });

  test("a hand-made request by a viewer is refused by the API and told in plain words", async () => {
    browser = openBrowser(ask, dashboard.base, dashboard.base);
    await browser.logIn("bob");
    const { status, body } = await press(drain);
    assert.equal(status, 403);
    assert.deepEqual(JSON.parse(body), { outcome: "refused", message: "Your role does not allow this. Nothing was changed." });
    assert.equal(changes().length, 1, "the API decided");
    assert.equal(api.state.tenants.globex.handler.data.workers[0].status, "ONLINE");
  });

  test("another website cannot cause a change", async () => {
    for (const [name, options, code] of [
      ["another origin", { from: "https://evil.example" }, 403],
      ["no origin", { from: null }, 403],
      ["the origin null", { from: "null" }, 403],
      ["another site by its own header", { headers: { "Sec-Fetch-Site": "cross-site" } }, 403],
      ["a neighbouring site", { headers: { "Sec-Fetch-Site": "same-site" } }, 403],
      ["a form", { headers: { "Content-Type": "application/x-www-form-urlencoded" } }, 415],
      ["a form that looks like JSON", { headers: { "Content-Type": "text/plain" } }, 415],
    ]) {
      const { status, headers } = await press(drain, options);
      assert.equal(status, code, name);
      assert.equal(headers["access-control-allow-origin"], undefined, name);
    }
    assert.equal((await browser.get(PATH)).status, 405, "a link or a picture is a GET");
    assert.equal(api.state.requests.length, 0, "the API was asked nothing");
  });

  test("what is not a change of a worker is refused before the API is asked", async () => {
    for (const sent of ["", "{", "[]", "null", { action: "drain" }, { ...drain, action: "provision" }, `{"action":"${"x".repeat(17_000)}"}`]) {
      assert.equal((await press(sent)).status, 400, JSON.stringify(sent).slice(0, 40));
    }
    assert.equal((await press(drain, {}, "/actions/workers/not-a-uuid")).status, 400);
    assert.equal((await press(drain, {}, "/actions/workers/..%2Fapi-keys")).status, 400);
    assert.equal(api.state.requests.length, 0);
  });

  test("a session that has ended leads to the login and back, and nothing is changed", async () => {
    api.state.sessions.clear();
    for (const step of ["the API does not know the session", "there is no session"]) {
      const { status, body } = await press(drain);
      assert.equal(status, 401, step);
      const answer = JSON.parse(body);
      assert.equal(answer.outcome, "ended");
      assert.equal(answer.login, `/login?next=${encodeURIComponent(`/workers/${WORKER_ID}`)}`);
      browser.jar.clear();
    }
    assert.equal(changes().length, 0);
    await browser.logIn("ada", { next: `/workers/${WORKER_ID}` });
    assert.equal(changes().length, 0, "the login does not make up for it");
    assert.equal(worker1().status, "ONLINE");
  });

  test("an answer that is lost is not called a failure or a success", async () => {
    for (const status of [500, 503]) {
      api.state.fail.change = () => ({ status, body: { error: { code: "INTERNAL_ERROR", message: "API-MESSAGE-NOT-SHOWN" } } });
      const { status: code, body } = await press(drain);
      assert.equal(code, 502);
      assert.deepEqual(JSON.parse(body), NOT_KNOWN);
    }
    assert.equal(changes().length, 2, "never repeated by itself");
    // The API answers 404 to draining a worker that was disabled between the two calls.
    api.state.fail.change = () => ({ status: 404, body: {} });
    assert.match(JSON.parse((await press(drain)).body).message, /removed or disabled a moment ago/);
    api.state.fail.change = () => ({ status: 422, body: { error: { message: "API-MESSAGE-NOT-SHOWN" } } });
    const refused = JSON.parse((await press(drain)).body);
    assert.equal(refused.message, "The API did not accept this. Nothing was changed.");
  });

  test("a change that is never answered ends as not known, and is sent once", async () => {
    api.state.fail.change = () => new Promise(() => {});
    const started = Date.now();
    const { status, body } = await press(drain);
    assert.deepEqual([status, JSON.parse(body)], [502, NOT_KNOWN]);
    assert(Date.now() - started < 30_000, "before the browser gives up");
    assert.equal(changes().length, 1);
  });

  test("a worker that cannot be read is left alone", async () => {
    api.state.fail.data = (url) => (url.pathname === API_PATH ? { status: 500, body: {} } : undefined);
    assert.match(JSON.parse((await press(drain)).body).message, /did not answer properly\. Nothing was changed/);
    api.state.fail = {};
    api.state.tenants.acme.handler.data.workers = [];
    assert.match(JSON.parse((await press(drain)).body).message, /not known here any more\. Nothing was changed/);
    api.state.tenants.acme.handler.data.workers = [worker({ status: "BRAND_NEW" })];
    assert.match(JSON.parse((await press(drain)).body).message, /could not be read\. Nothing was changed/);
    assert.equal(changes().length, 0);
    assert.equal(reads().length, 3);
  });
});

test("with the shared key there is no button, and the route does not exist", TIMEOUT, async () => {
  const api = await startFakeApi(defaultHandler);
  const dashboard = await startDashboard({ BROWSERFLEET_DASHBOARD_API_URL: api.url, BROWSERFLEET_DASHBOARD_API_KEY: API_KEY });
  try {
    const { body } = await dashboard.get(`/workers/${WORKER_ID}`);
    assert.doesNotMatch(body, /data-action=|can look, not change/);
    assert.match(testid(body, "worker-answer"), /^It can take/);
    api.state.requests.length = 0;
    const { status } = await ask(dashboard.base, PATH, {
      method: "POST",
      headers: {
        Origin: dashboard.base,
        "Content-Type": "application/json",
        Cookie: `bf_session=${contract.routes.complete.ok.body.session_token}`,
      },
      body: JSON.stringify({ action: "drain", state: "open", jobs: 1 }),
    });
    assert.equal(status, 404);
    assert.equal(api.state.requests.length, 0);
    assert.deepEqual(api.state.violations, []);
  } finally {
    await dashboard.stop();
    await api.close();
  }
});
