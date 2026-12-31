// The buttons that cancel a job or run it again: their words and rules from the sources, and the dashboard's own route
// against an API that follows login-contract.json. As in actions.test.mjs, what the buttons do in a browser (focus,
// the tick box, a refresh under an open question) needs a browser and is not covered here.
import assert from "node:assert/strict";
import { after, before, beforeEach, describe, test } from "node:test";
import { NOT_KNOWN, createSender, movedOn, readAnswer } from "../app/lib/actions.ts";
import { deadlinePassed, jobConflict, jobDone, jobMovedOn, jobOffers, lastRunUnknown, parseJobChange, ranWorkflowLast, runFinished } from "../app/lib/job-actions.ts";
import { JOB_STATES } from "../app/lib/types.ts";
import { startDashboard } from "./support/dashboard.mjs";
import { API_KEY, JOB_ID, MISSING_ID, attempt, event, jobDetail, makeHandler, startFakeApi, workflow, workflowVersion } from "./support/fake-api.mjs";
import { ask, askWhenUp } from "./support/hosts.mjs";
import { testid, visibleText } from "./support/html.mjs";
import { contract, openBrowser, startLoginApi } from "./support/login-api.mjs";

const TIMEOUT = { timeout: 180_000 };
const PATH = `/actions/jobs/${JOB_ID}`;
const API_PATH = `/api/v1/jobs/${JOB_ID}`;
const offered = (status, { version = 4, unknown = false } = {}) => jobOffers({ id: JOB_ID, status, version }, unknown);
const cancel = { action: "cancel", version: 4, confirmed: false };
const retry = { action: "retry", version: 4, confirmed: false };

test("a job whose deadline has passed is known as one that cannot be retried", () => {
  const now = Date.parse("2026-12-27T12:00:00Z");
  const passed = (status, deadline_at) => deadlinePassed({ status, deadline_at }, now);
  for (const status of ["FAILED", "TIMED_OUT"]) {
    assert.equal(passed(status, "2026-12-27T11:59:59Z"), true, status);
    for (const deadline of ["2026-12-27T12:00:01Z", null, "soon"]) assert.equal(passed(status, deadline), false, `${status} ${deadline}`);
  }
  assert.equal(passed("RUNNING", "2026-12-27T11:59:59Z"), false, "it can still be cancelled");
});

test("each state offers its own action, and an ended, unknown or versionless job none", () => {
  const expected = {
    QUEUED: "cancel", RETRY_PENDING: "cancel", DISPATCHED: "cancel", RUNNING: "cancel", FAILED: "retry", TIMED_OUT: "retry",
  };
  for (const status of JOB_STATES) {
    assert.deepEqual(offered(status).map(({ id }) => id), expected[status] ? [expected[status]] : [], status);
  }
  for (const status of [null, "", "BRAND_NEW", "toString"]) assert.deepEqual(offered(status), [], String(status));
  for (const version of [null, 0, -1, 1.5, 2 ** 53]) assert.deepEqual(offered("RUNNING", { version }), [], String(version));
});

test("the question says what a cancel does to the job", () => {
  for (const status of ["QUEUED", "RETRY_PENDING"]) assert.match(offered(status)[0].told[0], /so it ends now\.$/);
  for (const status of ["DISPATCHED", "RUNNING"]) {
    const [offer] = offered(status);
    assert.equal(offer.told[0], "The worker is told to stop; if the job finishes first, its result counts.");
    assert.match(offer.told[1], /does not get the order, or cannot stop a job, the job may run on to its end/);
  }
  const [offer] = offered("RUNNING");
  assert.deepEqual([offer.path, offer.body, offer.bad, offer.tick], [PATH, cancel, true, undefined]);
});

test("a retry after an unknown outcome has a box to tick, and any other one can still get it", () => {
  const [unsure] = offered("FAILED", { unknown: true });
  assert.equal(unsure.told[0], "This run may already have done its work on the website. Check there first.");
  assert.match(unsure.tick, /I have checked the website/);
  assert.deepEqual(unsure.body, { ...retry, confirmed: true });

  const [plain] = offered("TIMED_OUT");
  assert.equal(plain.tick, undefined);
  assert.deepEqual(plain.body, retry);
  assert.equal(plain.followUp.tick, unsure.tick);
  assert.match(plain.followUp.told[0], /^Nothing was changed yet/);
  assert.deepEqual(plain.followUp.body, { ...retry, confirmed: true });
  assert.equal(movedOn(plain.followUp, [plain]), false, "it is about the same job as the button");
});

test("a retry after a run that finished its work says that it repeats it", () => {
  const run = (id, status) => attempt({ id, status, outcome_unknown: false });
  assert.equal(runFinished([run("a", "SUCCEEDED"), run("b", "FAILED")]), true);
  assert.equal(runFinished([run("a", "FAILED")]), false);
  assert.equal(runFinished(null), false, "not known here: the API finds it out");

  const [again] = jobOffers({ id: JOB_ID, status: "FAILED", version: 4 }, false, "finished");
  assert.match(again.question, /already finished its work\?$/);
  assert.match(again.told[0], /so a retry repeats it/);
  assert.match(again.tick, /already done/);
  assert.deepEqual([again.body, again.bad, again.followUp], [{ ...retry, confirmed: true }, true, undefined]);
});

test("a retry after a workflow that ran and failed says that the action may have happened", () => {
  const run = (id, error_code) => attempt({ id, status: "FAILED", error_code, outcome_unknown: false });
  const started = (...ids) => ids.map((attempt_id) => event({ event_type: "job.started", attempt_id }));
  for (const code of ["WORKFLOW_ERROR", "RESULT_TOO_LARGE", "RESULT_NOT_SERIALIZABLE"]) assert.equal(ranWorkflowLast([run("a", code)], started("a")), true, code);
  assert.equal(ranWorkflowLast([run("a", "WORKFLOW_ERROR"), run("b", "WORKER_LOST")], started("a", "b")), false);
  assert.equal(ranWorkflowLast([run("a", "WORKFLOW_ERROR")], started()), false, "never granted");
  assert.equal(ranWorkflowLast(null, null), false);

  const [acted] = jobOffers({ id: JOB_ID, status: "FAILED", version: 4 }, false, "acted");
  assert.match(acted.question, /may already have happened\?$/);
  assert.match(acted.told[0], /may already have happened/);
  assert.match(acted.tick, /may run again/);
  assert.deepEqual([acted.body, acted.bad, acted.followUp], [{ ...retry, confirmed: true }, true, undefined]);
});

test("a question is outdated as soon as the job has another version", () => {
  const [open] = offered("RUNNING", { version: 4 });
  assert.equal(movedOn(open, offered("RUNNING", { version: 4 })), false);
  assert.equal(movedOn(open, offered("RUNNING", { version: 7 })), true, "running again is another run");
  assert.equal(movedOn(open, offered("SUCCEEDED", { version: 5 })), true);
  assert.equal(movedOn(open, null), false, "the job could not be read");
});

test("the last run is the latest one that was granted and not handed back", () => {
  const run = (id, status, outcome_unknown = false) => attempt({ id, status, outcome_unknown });
  const started = (...ids) => ids.map((attempt_id) => event({ event_type: "job.started", attempt_id }));
  assert.equal(lastRunUnknown([run("a", "LOST", true)], started("a")), true);
  assert.equal(lastRunUnknown([run("a", "LOST", true), run("b", "FAILED")], started("a", "b")), false);
  for (const status of ["REJECTED", "EXPIRED"]) {
    assert.equal(lastRunUnknown([run("a", "LOST", true), run(status, status)], started("a", status)), true, status);
  }
  assert.equal(lastRunUnknown([run("a", "LOST", true), run("b", "FAILED")], started("a")), true, "b was never granted");
  assert.equal(lastRunUnknown([run("a", "LOST", true)], null), true, "without the events the attempts have to do");
  assert.equal(lastRunUnknown([], started()), false);
  assert.equal(lastRunUnknown(null, null), false, "not known here: the API finds it out");
});

test("only the three known fields with known values are a change", () => {
  assert.deepEqual(parseJobChange(cancel), cancel);
  assert.deepEqual(parseJobChange({ ...retry, confirmed: true }), { ...retry, confirmed: true });
  for (const wrong of [
    null, [], "retry", {}, { action: "retry" }, { ...retry, more: 1 }, { ...retry, action: "toString" }, { ...retry, action: 1 },
    { ...retry, version: "4" }, { ...retry, version: 0 }, { ...retry, version: 1.5 }, { ...retry, version: 2 ** 53 },
    { ...retry, confirmed: 1 }, { ...retry, confirmed: null }, { ...cancel, confirmed: true },
  ]) {
    assert.equal(parseJobChange(wrong), undefined, JSON.stringify(wrong));
  }
});

test("nothing is sent before the box is ticked, and two clicks send one request", async () => {
  const [unsure] = offered("FAILED", { unknown: true });
  const sent = [];
  let finish;
  const send = createSender((path, init) => {
    sent.push([path, JSON.parse(init.body)]);
    return new Promise((resolve) => (finish = resolve));
  });
  assert.equal(send(unsure), null);
  assert.equal(send(unsure, false), null);
  assert.equal(sent.length, 0);
  const first = send(unsure, true);
  assert.equal(send(unsure, true), null, "one is on its way");
  finish({ json: async () => ({ outcome: "changed", message: "m", followUp: true, extra: 1 }) });
  assert.deepEqual(await first, { outcome: "changed", message: "m", followUp: true });
  assert.deepEqual(sent, [[PATH, { ...retry, confirmed: true }]]);
  for (const followUp of [false, 1, "true", {}]) {
    assert.equal("followUp" in readAnswer({ outcome: "changed", message: "m", followUp }), false, String(followUp));
  }
});

test("each refusal has its own words, and each says that nothing was changed", () => {
  const said = new Set();
  for (const code of ["WORKFLOW_DISABLED", "DEADLINE_PASSED", "OUTCOME_UNKNOWN", "RETRY_LIMIT_REACHED", "INVALID_JOB_TRANSITION"]) {
    const words = jobConflict("retry", code);
    assert.match(words, /Nothing was changed\./, code);
    assert.doesNotMatch(words, /[A-Z]{2,}|_/, "no code");
    said.add(words);
  }
  assert.equal(said.size, 5);
  assert.match(jobConflict("cancel", "JOB_TERMINAL"), /cannot be cancelled/);
  for (const code of [undefined, "toString", "BRAND_NEW"]) assert.equal(jobConflict("retry", code), undefined);
  assert.equal(jobMovedOn("RUNNING"), "The job has moved on (now RUNNING). Nothing was changed.");
  assert.equal(jobMovedOn(null), "The job has moved on. Nothing was changed.");
  assert.equal(jobDone("cancel", "CANCELLED"), "Done: you cancelled the job.");
  assert.match(jobDone("cancel", "CANCEL_REQUESTED"), /asked for the job to be stopped/);
});

describe("the route, with login", TIMEOUT, () => {
  let api;
  let dashboard;
  let browser;
  const data = () => api.state.tenants.acme.handler.data;
  const seen = (changes) => Object.assign(data().jobDetail, changes);
  const press = (change, { headers, ...options } = {}, path = PATH) =>
    browser.post(path, {
      dest: "empty",
      body: typeof change === "string" ? change : JSON.stringify(change),
      headers: { "Content-Type": "application/json", "Sec-Fetch-Site": "same-origin", ...headers },
      ...options,
    });
  const changes = () => api.state.requests.filter(({ method, path }) => method === "POST" && path.startsWith("/api/v1/jobs/"));
  const open = async (person) => {
    browser = openBrowser(ask, dashboard.base, dashboard.base);
    await browser.logIn(person);
    api.state.requests = [];
  };
  const refuse = (status, code) => () => ({ status, body: { error: { code, message: "API-MESSAGE-NOT-SHOWN" } } });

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
    for (const { handler } of Object.values(api.state.tenants)) {
      Object.assign(handler.data, { jobDetail: jobDetail(), attempts: [attempt()], events: [event()] });
    }
    await open("ada");
  });
  after(async () => {
    await dashboard?.stop();
    await api?.close();
  });

  test("an operator gets the button that fits the state, a viewer gets one line instead", async () => {
    for (const [status, action] of [["RUNNING", "cancel"], ["FAILED", "retry"], ["SUCCEEDED", null], ["CANCEL_REQUESTED", null]]) {
      seen({ status });
      const { body } = await browser.get(`/jobs/${JOB_ID}`);
      const buttons = [...body.matchAll(/data-action="([a-z]+)"/g)].map(([, id]) => id);
      assert.deepEqual(buttons, action ? [action] : [], status);
      assert.equal(testid(body, "look-only"), undefined);
      assert.equal(body.includes(browser.jar.get("bf_session").value), false);
    }

    await open("bob");
    const { body } = await browser.get(`/jobs/${JOB_ID}`);
    assert.doesNotMatch(body, /data-action=/);
    assert.equal(testid(body, "look-only"), "Your role (viewer) can look, not change.");
    api.state.tenants.globex.handler.data.jobDetail.status = "SUCCEEDED";
    assert.equal(testid((await browser.get(`/jobs/${JOB_ID}`)).body, "look-only"), undefined, "nobody has a button there");
  });

  test("beside the list only a chosen job has buttons, and they keep their place when it cannot be read", async () => {
    seen({ status: "RUNNING" });
    const actions = (body) => [...body.matchAll(/data-action="([a-z]+)"/g)].map(([, id]) => id);
    assert.deepEqual(actions((await browser.get("/jobs")).body), []);
    assert.deepEqual(actions((await browser.get(`/jobs?job=${JOB_ID}`)).body), ["cancel"]);
    api.state.fail.data = (url) => (url.pathname === API_PATH ? { status: 500, body: {} } : undefined);
    const { body } = await browser.get(`/jobs?job=${JOB_ID}`);
    assert(body.includes('<div class="actions" tabindex="-1">'));
    assert.deepEqual(actions(body), []);
  });

  test("the page asks for the tick when it knows that the outcome is unknown", async () => {
    const page = async () => (await browser.get(`/jobs/${JOB_ID}`, { dest: "empty", headers: { RSC: "1" } })).body;
    // The first question of the offers; the follow-up holds the same words further inside.
    const firstQuestion = (tree) => /"offers":\[\{.*?"question":"([^"]*)"/.exec(tree)?.[1];
    seen({ status: "FAILED" });
    assert.equal(firstQuestion(await page()), "Run this job again?");
    const lost = attempt({ status: "LOST", outcome_unknown: true });
    Object.assign(data(), { attempts: [lost], events: [event({ event_type: "job.started", attempt_id: lost.id })] });
    assert.match(firstQuestion(await page()), /although it is not known what the last run did/);

    // A workflow that ran and failed: the box is asked for unless the version is safe to repeat.
    const failed = attempt({ status: "FAILED", error_code: "WORKFLOW_ERROR" });
    Object.assign(data(), { attempts: [failed], events: [event({ event_type: "job.started", attempt_id: failed.id })] });
    data().workflows = [workflow({ id: data().jobDetail.workflow_family_id })];
    data().versions = [workflowVersion({ retry_safe: false })];
    assert.match(firstQuestion(await page()), /although its action may already have happened/);
    data().versions = [workflowVersion({ retry_safe: true })];
    assert.equal(firstQuestion(await page()), "Run this job again?");

    data().attempts = [attempt({ status: "SUCCEEDED" })];
    assert.match(firstQuestion(await page()), /although an earlier run already finished its work/);
  });

  test("a retry that the deadline rules out is not offered, and the page says why", async () => {
    seen({ status: "TIMED_OUT", deadline_at: "2020-01-01T00:00:00Z" });
    const { body } = await browser.get(`/jobs/${JOB_ID}`);
    assert.doesNotMatch(body, /data-action=/);
    assert.match(testid(body, "too-late") ?? "", /deadline has passed/);
    seen({ status: "TIMED_OUT", deadline_at: null });
    assert.equal(testid((await browser.get(`/jobs/${JOB_ID}`)).body, "too-late"), undefined);
  });

  test("where the answer stands stays when the job cannot be read, and goes with a job that is not here", async () => {
    const place = async () => {
      const shown = await browser.get(`/jobs/${JOB_ID}`);
      const tree = await browser.get(`/jobs/${JOB_ID}`, { dest: "empty", headers: { RSC: "1" } });
      const [, key] = /\["\$","\$L[0-9a-f]+","([0-9a-f-]{36})",\{"offers":/.exec(tree.body) ?? [];
      return { ...shown, place: shown.body.includes('<div class="actions" tabindex="-1">'), key };
    };
    const good = await place();
    assert.deepEqual([good.place, good.key], [true, JOB_ID]);

    api.state.fail.data = (url) => (url.pathname === API_PATH ? { status: 500, body: {} } : undefined);
    const unread = await place();
    assert.deepEqual([unread.place, unread.key], [true, JOB_ID]);
    assert.match(unread.body, /data-testid="problem-kind"/);
    assert.doesNotMatch(unread.body, /data-action=|data-testid="look-only"/);

    api.state.fail = { session: () => ({ status: 500, body: {} }) };
    const nobody = await place();
    assert.deepEqual([nobody.place, nobody.key], [true, JOB_ID]);
    assert.doesNotMatch(nobody.body, /data-action=|data-testid="look-only"/, "it is not known what the person may do");

    api.state.fail = {};
    data().jobDetail.id = MISSING_ID;
    const gone = await place();
    assert.deepEqual([gone.place, gone.key], [false, undefined]);
    assert.match(visibleText(gone.body), /Not found/);
  });

  test("a confirmed change reaches the API once, with the version that was seen and the person's session", async () => {
    const session = browser.jar.get("bf_session").value;
    for (const [status, change, search, after, words] of [
      ["RUNNING", cancel, "", "CANCEL_REQUESTED", /asked for the job to be stopped/],
      ["DISPATCHED", cancel, "", "CANCEL_REQUESTED", /asked for the job to be stopped/],
      ["QUEUED", cancel, "", "CANCELLED", /you cancelled the job/],
      ["RETRY_PENDING", cancel, "", "CANCELLED", /you cancelled the job/],
      ["FAILED", retry, "", "QUEUED", /back into the queue/],
      ["TIMED_OUT", { ...retry, confirmed: true }, "?confirm_unknown_outcome=true", "QUEUED", /back into the queue/],
    ]) {
      seen({ status, version: 4 });
      api.state.requests = [];
      const { status: code, body, headers } = await press(change);
      assert.equal(code, 200, body);
      assert.equal(headers["cache-control"], "no-store");
      assert.equal(JSON.parse(body).outcome, "done");
      assert.match(JSON.parse(body).message, words, status);
      assert.deepEqual(
        changes().map((sent) => [sent.path, sent.search, sent.ifMatch, sent.authorization, sent.body]),
        [[`${API_PATH}/${change.action}`, search, '"4"', `Bearer ${session}`, ""]],
      );
      assert.deepEqual([data().jobDetail.status, data().jobDetail.version], [after, 5]);
      assert.equal(body.includes(session), false);
    }
    assert.deepEqual(api.state.violations, []);
    assert.equal(dashboard.output().includes(session), false, "the session is in no log line");
  });

  test("a job that has moved on is left alone, and the person is told what is so now", async () => {
    seen({ status: "SUCCEEDED", version: 5 });
    const { status, body } = await press(cancel);
    assert.equal(status, 409);
    assert.deepEqual(JSON.parse(body), { outcome: "changed", message: "The job has moved on (now SUCCEEDED). Nothing was changed." });
    assert.equal(changes().length, 1, "never sent again by itself");
    assert.equal(data().jobDetail.status, "SUCCEEDED");

    // A state this dashboard does not know, or one that cannot be read, is not repeated.
    seen({ status: "BRAND_NEW" });
    assert.equal(JSON.parse((await press(cancel)).body).message, "The job has moved on. Nothing was changed.");
    api.state.fail.data = () => ({ status: 500, body: {} });
    assert.equal(JSON.parse((await press(cancel)).body).message, "The job has moved on. Nothing was changed.");
  });

  test("the same change sent twice happens once", async () => {
    seen({ status: "FAILED" });
    await press(retry);
    assert.match(JSON.parse((await press(retry)).body).message, /moved on \(now QUEUED\)/);
    assert.deepEqual([data().jobDetail.version, data().jobDetail.max_attempts], [5, 4]);
  });

  test("an unknown outcome that only the API knows of leads to the question with the box", async () => {
    seen({ status: "FAILED" });
    data().attempts = [attempt({ status: "LOST", outcome_unknown: true })];
    const { status, body } = await press(retry);
    assert.equal(status, 409);
    const answer = JSON.parse(body);
    assert.deepEqual([answer.outcome, answer.followUp], ["changed", true]);
    assert.match(answer.message, /Nothing was changed/);
    assert.deepEqual([data().jobDetail.status, changes().length], ["FAILED", 1]);
    assert.equal(JSON.parse((await press({ ...retry, confirmed: true })).body).outcome, "done");
  });

  test("each reason of the API is told in plain words, never in its own", async () => {
    for (const [code, change, words] of [
      ["WORKFLOW_DISABLED", retry, /workflow is disabled/],
      ["DEADLINE_PASSED", retry, /deadline has passed.*Submit a new job/],
      ["OUTCOME_UNKNOWN", retry, /may already have been done/],
      ["RETRY_LIMIT_REACHED", retry, /highest number there is/],
      ["INVALID_JOB_TRANSITION", retry, /Only a job that failed or ran out of time/],
      ["JOB_TERMINAL", cancel, /cannot be cancelled/],
    ]) {
      api.state.fail.change = refuse(409, code);
      const { status, body } = await press(change);
      assert.equal(status, 409, code);
      assert.equal(JSON.parse(body).outcome, "changed", code);
      assert.match(JSON.parse(body).message, words, code);
      assert.match(JSON.parse(body).message, /Nothing was changed/, code);
      assert.equal(body.includes("API-MESSAGE") || body.includes(code), false, code);
    }
    for (const [status, code] of [[409, "BRAND_NEW"], [400, "INVALID_IF_MATCH"], [422, "VALIDATION_ERROR"], [428, "PRECONDITION_REQUIRED"]]) {
      api.state.fail.change = refuse(status, code);
      const { body } = await press(cancel);
      assert.deepEqual(JSON.parse(body), { outcome: "refused", message: "The API did not accept this. Nothing was changed." }, code);
    }
    api.state.fail.change = refuse(404, "JOB_NOT_FOUND");
    assert.match(JSON.parse((await press(cancel)).body).message, /not known here any more\. Nothing was changed/);
  });

  test("a hand-made request by a viewer is refused by the API and told in plain words", async () => {
    await open("bob");
    const { status, body } = await press(cancel);
    assert.equal(status, 403);
    assert.deepEqual(JSON.parse(body), { outcome: "refused", message: "Your role does not allow this. Nothing was changed." });
    assert.equal(changes().length, 1, "the API decided");
    assert.equal(api.state.tenants.globex.handler.data.jobDetail.status, "RUNNING");
  });

  test("another website cannot cause a change, and what is not a change is refused before the API is asked", async () => {
    for (const [name, options, code] of [
      ["another origin", { from: "https://evil.example" }, 403],
      ["no origin", { from: null }, 403],
      ["the origin null", { from: "null" }, 403],
      ["another site by its own header", { headers: { "Sec-Fetch-Site": "cross-site" } }, 403],
      ["a form", { headers: { "Content-Type": "application/x-www-form-urlencoded" } }, 415],
    ]) {
      assert.equal((await press(cancel, options)).status, code, name);
    }
    assert.equal((await browser.get(PATH)).status, 405, "a link or a picture is a GET");
    for (const sent of ["", "[]", { action: "cancel" }, { ...cancel, confirmed: true }, { ...cancel, version: '4"' }]) {
      assert.equal((await press(sent)).status, 400, JSON.stringify(sent));
    }
    assert.equal((await press(cancel, {}, "/actions/jobs/not-a-uuid")).status, 400);
    assert.equal((await press(cancel, {}, "/actions/jobs/..%2Fworkers")).status, 400);
    assert.equal(api.state.requests.length, 0);
  });

  test("a session that has ended leads to the login and back, and nothing is changed", async () => {
    api.state.sessions.clear();
    const { status, body } = await press(cancel);
    assert.equal(status, 401);
    const answer = JSON.parse(body);
    assert.deepEqual([answer.outcome, answer.login], ["ended", `/login?next=${encodeURIComponent(`/jobs/${JOB_ID}`)}`]);
    assert.equal(data().jobDetail.status, "RUNNING");
  });

  test("an answer that is lost is not called a failure or a success", async () => {
    api.state.fail.change = refuse(500, "INTERNAL_ERROR");
    const { status, body } = await press(cancel);
    assert.deepEqual([status, JSON.parse(body)], [502, NOT_KNOWN]);
    assert.equal(changes().length, 1, "never repeated by itself");
  });
});

test("with the shared key there is no button, and the route does not exist", TIMEOUT, async () => {
  const api = await startFakeApi(makeHandler());
  const dashboard = await startDashboard({ BROWSERFLEET_DASHBOARD_API_URL: api.url, BROWSERFLEET_DASHBOARD_API_KEY: API_KEY });
  try {
    const { body } = await dashboard.get(`/jobs/${JOB_ID}`);
    assert.match(body, /data-testid="job-status"/);
    assert.doesNotMatch(body, /data-action=|can look, not change/);
    api.state.requests.length = 0;
    const { status } = await ask(dashboard.base, PATH, {
      method: "POST",
      headers: {
        Origin: dashboard.base,
        "Content-Type": "application/json",
        Cookie: `bf_session=${contract.routes.complete.ok.body.session_token}`,
      },
      body: JSON.stringify(cancel),
    });
    assert.equal(status, 404);
    assert.equal(api.state.requests.length, 0);
    assert.deepEqual(api.state.violations, []);
  } finally {
    await dashboard.stop();
    await api.close();
  }
});
