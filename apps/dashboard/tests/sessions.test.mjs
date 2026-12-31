// Browser sessions: the words and the questions from the sources, and the pages and the route against an API that
// follows login-contract.json. What the buttons do in a browser is that of every button and is not covered here.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { after, before, beforeEach, describe, test } from "node:test";
import { parseSessionChange, runOutcome, sessionOffers, sessionState, stateExplained, timeSpan } from "../app/lib/browser-sessions.ts";
import { reasonLabel } from "../app/lib/fleet.ts";
import { parseBrowserSession, parseSessionRunPage } from "../app/lib/guards.ts";
import { startDashboard } from "./support/dashboard.mjs";
import { MISSING_ID, SESSION_ID, browserSession, sessionRun } from "./support/fake-api.mjs";
import { ask, askWhenUp } from "./support/hosts.mjs";
import { testid, testids, visibleText } from "./support/html.mjs";
import { openBrowser, startLoginApi } from "./support/login-api.mjs";

const TIMEOUT = { timeout: 180_000 };
const JOB = "11111111-1111-4111-8111-111111111111";
const offers = (changes) => sessionOffers(parseBrowserSession(browserSession(changes)));
const ids = (changes) => offers(changes).map(({ id }) => id);

test("every state of the API has a word and an explanation", () => {
  const source = readFileSync(new URL("../../api/browserfleet_api/sessions/service.py", import.meta.url), "utf8");
  const states = [...source.match(/^SessionStatus = Literal\[([^\]]*)\]/m)[1].matchAll(/"([a-z_]+)"/g)].map((match) => match[1]);
  assert.equal(states.length, 5, "the states are found");
  for (const status of states) {
    assert.notEqual(sessionState(status).word, "Unknown", status);
    assert.doesNotMatch(stateExplained(parseBrowserSession(browserSession({ status }))), /does not know/, status);
  }
  assert.equal(sessionState("__proto__").word, "Unknown");
  assert.equal(sessionState("needs_reset").tone, "warn", "amber, as a job that ran out of time: red is for what failed");
});

test("every way a run can end for the session is a sentence", () => {
  const source = readFileSync(new URL("../../api/browserfleet_api/sessions/leases.py", import.meta.url), "utf8");
  const outcomes = [...source.match(/class LeaseOutcome\(StrEnum\):([\s\S]*?)\r?\n\r?\ndef /)[1].matchAll(/= "([a-z_]+)"/g)].map((match) => match[1]);
  assert(outcomes.includes("saved") && outcomes.includes("lost"), "the outcomes are found");
  for (const outcome of outcomes) assert.doesNotMatch(runOutcome(sessionRun({ outcome })), /does not know/, outcome);

  const protocol = readFileSync(new URL("../../api/browserfleet_api/workers/protocol.py", import.meta.url), "utf8");
  const reasons = [...protocol.match(/^SessionNotSavedReason = Literal\[([^\]]*)\]/m)[1].matchAll(/"([a-z_]+)"/g)].map((match) => match[1]);
  assert(reasons.length > 0, "the reasons are found");
  for (const reason of reasons) assert.match(runOutcome(sessionRun({ outcome: "not_sent", not_saved_reason: reason })), /not saved: .+\.$/, reason);

  assert.equal(runOutcome(sessionRun()), "Saved a new state (version 3).");
  assert.equal(runOutcome(sessionRun({ outcome: null, status: "active" })), "Has the session now.");
});

test("the buttons that are offered follow the state", () => {
  for (const status of ["available", "in_use", "needs_reset"]) assert.deepEqual(ids({ status }), ["reset", "revoke"], status);
  for (const status of ["revoked", "expired", "something_new", null]) assert.deepEqual(ids({ status }), [], String(status));
  // A revoked session that a job still has: the API takes the revoke again, to ask the run to stop.
  assert.deepEqual(ids({ status: "revoked", current_job_id: JOB }), ["revoke"]);
});

test("reset and revoke say what they will do before they do it", () => {
  const [reset, revoke] = offers({ status: "in_use", current_job_id: JOB });
  assert.match(reset.told.join(" "), /thrown away for good.*starts logged out.*what it saves is thrown away/);
  assert.match(revoke.told.join(" "), /cannot be undone.*asked to stop.*does not log you out at the website/);
  assert.equal(reset.path, `/actions/sessions/${SESSION_ID}`);
  assert.notEqual(revoke.state, offers({})[1].state, "a job that took it meanwhile is told in the open question");
  assert.doesNotMatch(offers({ state_version: null })[0].told.join(" "), /thrown away/);
});

test("only the two changes are taken from a browser", () => {
  assert.equal(parseSessionChange({ action: "reset" }), "reset");
  assert.equal(parseSessionChange({ action: "revoke" }), "revoke");
  for (const wrong of [null, {}, { action: "delete" }, { action: "../x" }, { action: "reset", more: 1 }]) {
    assert.equal(parseSessionChange(wrong), undefined, JSON.stringify(wrong));
  }
});

test("lengths of time and the waiting reason are words", () => {
  assert.deepEqual([604800, 86400, 7200, 90].map(timeSpan), ["7 days", "1 day", "2 hours", "90 seconds"]);
  assert.equal(timeSpan(null), null);
  // Also the wait after a lost run, when no job has the session.
  assert.equal(reasonLabel("SESSION_IN_USE"), "Waiting for its browser session to be free");
  assert.match(runOutcome(sessionRun({ outcome: "superseded" })), /reset or revoked.*or its lifetime ended/);
});

test("only the named fields are taken from an answer", () => {
  const read = parseBrowserSession({ ...browserSession(), storage_ref: "SECRET", data_key: "SECRET" });
  assert.equal(JSON.stringify(read).includes("SECRET"), false);
  assert.equal(parseBrowserSession(browserSession({ origins: [1] })).origins, null);
  assert.equal(parseSessionRunPage({ items: [{ worker_id: "x" }] }), undefined);
});

describe("the pages and the route, with login", TIMEOUT, () => {
  let api;
  let dashboard;
  let browser;
  const data = () => api.state.tenants.acme.handler.data;
  const PAGE = `/sessions/${SESSION_ID}`;
  const send = (body, { id = SESSION_ID, headers } = {}) =>
    browser.post(`/actions/sessions/${id}`, {
      dest: "empty",
      body: JSON.stringify(body),
      headers: { "Content-Type": "application/json", "Sec-Fetch-Site": "same-origin", ...headers },
    });
  const changes = () => api.state.requests.filter(({ method }) => method !== "GET");
  const open = async (person) => {
    browser = openBrowser(ask, dashboard.base, dashboard.base);
    await browser.logIn(person);
    api.state.requests = [];
  };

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
    Object.assign(api.state, { fail: {}, violations: [] });
    Object.assign(data(), { sessions: [browserSession()], runs: [sessionRun()] });
    await open("cleo");
  });
  after(async () => {
    await dashboard?.stop();
    await api?.close();
  });

  test("the list explains what a session is, and shows each one with its state", async () => {
    data().sessions = [browserSession(), browserSession({ id: MISSING_ID, name: "old", status: "needs_reset" })];
    const { status, body } = await browser.get("/sessions");
    assert.equal(status, 200);
    assert.match(testid(body, "what-a-session-is"), /saved login/);
    assert.deepEqual(testids(body, "session-name"), ["old", "portal-login"], "the one that needs somebody is first");
    assert.deepEqual(testids(body, "session-state"), ["Needs reset", "Ready"]);
    assert.match(body, /class="state-word state-warn" data-testid="session-state"/);
    assert.match(visibleText(body), /old has to be reset before a job can use it\./);
    assert.match(testid(body, "session-websites"), /^portal\.example\.com$/);
    assert.equal((body.match(/data-action="reset"/g) ?? []).length, 2, "an administrator has the buttons in the list too");
    assert.equal(testid(body, "look-only"), undefined);
  });

  test("the list has no buttons for others, and asks for the sessions once", async () => {
    await open("ada");
    const { body } = await browser.get("/sessions");
    assert.doesNotMatch(body, /data-action=/);
    assert.match(testid(body, "look-only"), /^Only administrators reset and revoke sessions\. Your role is operator\.$/);
    const asked = api.state.requests.map(({ path }) => path).filter((path) => path.startsWith("/api/v1/sessions"));
    assert.deepEqual(asked, ["/api/v1/sessions"], "no call for each row");
  });

  test("the answers of the list stay above it, also when it cannot be read", async () => {
    // As with the keys: that the browser then keeps the answer is React's part.
    const place = async () => testids((await browser.get("/sessions")).body, "session-answers").length;
    assert.equal(await place(), 1);
    api.state.fail.data = () => ({ status: 500, body: {} });
    assert.equal(await place(), 1);
    // Not knowing the person is no change of a session: an open question must not say so.
    api.state.fail = { session: () => ({ status: 500, body: {} }) };
    const { body } = await browser.get("/sessions", { dest: "empty", headers: { RSC: "1" } });
    assert.match(body, /"offers":null/);
    assert.doesNotMatch(body, /"offers":\[/);
  });

  test("the list gives the end that comes first, and none for a session that has ended", async () => {
    data().sessions = [
      browserSession({ idle_expires_at: "2027-01-04T10:00:00Z", expires_at: "2027-01-27T10:00:00Z" }),
      browserSession({ id: MISSING_ID, name: "old", status: "revoked" }),
    ];
    const { body } = await browser.get("/sessions");
    const [live, ended] = testids(body, "session-ends");
    assert.match(live, /2027-01-04/);
    assert.match(visibleText(body), /if not used before then/);
    assert.equal(ended, "Has ended");
  });

  test("with no session the page says how one is made and how to tell that sessions are off", async () => {
    data().sessions = [];
    const { body } = await browser.get("/sessions");
    assert.match(testid(body, "no-sessions"), /POST \/api\/v1\/sessions.*SESSIONS_DISABLED/);
  });

  test("one session shows its facts and history, and an administrator gets both buttons", async () => {
    const { status, body } = await browser.get(PAGE);
    assert.equal(status, 200);
    assert.equal(testid(body, "session-state"), "Ready");
    assert.equal(testid(body, "session-answer"), "Jobs can use it");
    assert.equal(testid(body, "session-version"), "version 3");
    assert.match(testid(body, "session-ends"), /^Ends 2027-01-05 09:00:00 UTC, if not used before then$/);
    assert.match(testid(body, "runs-say"), /^After its only run so far the login was saved/);
    assert.equal(testid(body, "run-outcome"), "Saved a new state (version 3).");
    assert.match(visibleText(body), /https:\/\/portal\.example\.com/);
    assert.match(body, /data-action="reset"/);
    assert.match(body, /data-action="revoke"/);
    assert.equal(testid(body, "look-only"), undefined);
  });

  test("a session that needs a reset while a job has it has not ended", async () => {
    data().sessions = [browserSession({ status: "needs_reset", current_job_id: "dddddddd-dddd-4ddd-8ddd-dddddddddddd", idle_expires_at: null })];
    const { body } = await browser.get(PAGE);
    assert.equal(testid(body, "session-idle"), "no date while a job has it");
  });

  test("an operator and a viewer get one line instead of buttons", async () => {
    for (const person of ["ada", "bob"]) {
      await open(person);
      if (person === "bob") Object.assign(api.state.tenants.globex.handler.data, { sessions: [browserSession()], runs: [] });
      const { body } = await browser.get(PAGE);
      assert.doesNotMatch(body, /data-action=/, person);
      assert.match(testid(body, "look-only"), /Only administrators/, person);
    }
  });

  test("a session of nobody here is not found", async () => {
    assert.equal((await browser.get(`/sessions/${MISSING_ID}`)).status, 404);
    assert.equal((await browser.get("/sessions/not-a-uuid")).status, 404);
  });

  test("reset and revoke are sent once with the person's session, and answered in plain words", async () => {
    for (const [action, words] of [["reset", /thrown away/], ["revoke", /revoked.*does not log you out/]]) {
      api.state.requests = [];
      const answer = JSON.parse((await send({ action })).body);
      assert.equal(answer.outcome, "done", action);
      assert.match(answer.message, words);
      assert.deepEqual(changes().map(({ path, body }) => [path, body]), [[`/api/v1/sessions/${SESSION_ID}/${action}`, ""]]);
    }
    const late = JSON.parse((await send({ action: "reset" })).body);
    assert.deepEqual([late.outcome, /nothing to reset/.test(late.message)], ["changed", true]);
    assert.deepEqual(api.state.violations, []);
  });

  test("the API decides who may, and nothing is sent for what is not a button's", async () => {
    await open("ada");
    const answer = JSON.parse((await send({ action: "revoke" })).body);
    assert.equal(answer.outcome, "refused");
    assert.equal(data().sessions[0].status, "available");
    api.state.requests = [];
    assert.equal((await send({ action: "delete" })).status, 400);
    assert.equal((await send({ action: "reset" }, { id: "not-a-uuid" })).status, 400);
    assert.equal((await send({ action: "reset" }, { headers: { "Sec-Fetch-Site": "cross-site" } })).status, 403);
    assert.deepEqual(changes(), []);
  });
});
