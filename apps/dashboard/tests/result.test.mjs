// The page of a job's result. The API decides who may see it, and what a workflow returned can hold text from any
// web page: it must stay text.
import assert from "node:assert/strict";
import test from "node:test";
import { startDashboard } from "./support/dashboard.mjs";
import {
  API_KEY,
  JOB_ID,
  MISSING_ID,
  SECRET_INPUT,
  SECRET_RESULT,
  envelope,
  jobDetail,
  makeHandler,
  startFakeApi,
} from "./support/fake-api.mjs";
import { ask, askWhenUp } from "./support/hosts.mjs";
import { h1Count, testid, testids, titleOf, visibleText } from "./support/html.mjs";
import { openBrowser, startLoginApi } from "./support/login-api.mjs";

const PATH = `/jobs/${JOB_ID}/result`;
const NO_RIGHT = { status: "SUCCEEDED", result: null, result_withheld: true, result_access: "restricted" };

const handler = makeHandler();
let failure = null; // what the API answers instead of the result
let api;
let dashboard;

test.before(async () => {
  api = await startFakeApi((url) => (failure && url.pathname.endsWith("/result") ? failure : handler(url)));
  dashboard = await startDashboard({ BROWSERFLEET_DASHBOARD_API_URL: api.url, BROWSERFLEET_DASHBOARD_API_KEY: API_KEY });
});
test.after(async () => {
  await dashboard?.stop();
  await api?.close();
});
test.beforeEach(() => {
  failure = null;
  handler.data.lacksResult = false;
  handler.data.jobDetail = jobDetail({ status: "SUCCEEDED", result_access: "job_readers" });
});

const markupOf = (body) => body.replace(/<script[\s\S]*?<\/script>/g, "");

test("each answer of the API has its own words", { timeout: 120_000 }, async () => {
  const none = (status) => ({ status, result: null, result_access: "job_readers" });
  const cases = [
    [NO_RIGHT, "This result is restricted.", /one key for everybody who opens it.*“result:read”.*your own key through the API/],
    [none("RUNNING"), "There is no result yet.", /^The job is still running\.$/],
    [none("QUEUED"), "There is no result yet.", /^The job is still waiting for a worker\.$/],
    [none("FAILED"), "This job has no result, because it failed.", /the API gives it with the attempt/],
    [none("TIMED_OUT"), "This job has no result, because it ran out of time.", /the API gives it with the attempt/],
    [none("CANCELLED"), "This job has no result, because it was cancelled.", /the API gives it with the attempt/],
    [{ ...none("FAILED"), result_access: "restricted" }, "This job has no result, because it failed.", /with the attempt, to those with the right “result:read”\.$/],
    [none("SUCCEEDED"), "The job succeeded, but no result is stored for it.", null],
    [{ status: "SUCCEEDED", result: {}, result_access: "job_readers" }, "The workflow returned an empty result.", null],
  ];
  for (const [changes, told, lead] of cases) {
    handler.data.jobDetail = jobDetail(changes);
    const { status, body } = await dashboard.get(PATH);
    assert.equal(status, 200, told);
    assert.equal(testid(body, "result-told"), told);
    if (lead === null) assert.equal(testid(body, "result-lead"), undefined, told);
    else assert.match(testid(body, "result-lead") ?? "", lead);
    assert.deepEqual(testids(body, "result-value"), [], told);
    assert((await dashboard.get(PATH, { rsc: true })).body.includes(told), `${told} is in the payload too`);
  }
});

test("a result is shown with its names, and says where it comes from", async () => {
  handler.data.jobDetail.result = { title: SECRET_RESULT, count: 3, items: [{ id: "INV-1" }], nothing: null, blank: "" };
  const { status, body } = await dashboard.get(PATH);
  assert.equal(status, 200);
  assert.equal(h1Count(body), 1);
  assert.equal(titleOf(body), `Result of job ${JOB_ID.slice(0, 8)} | BrowserFleet`);
  assert.equal(testid(body, "result-of"), "example.page_title 1.0.0");
  assert.match(testid(body, "result-source") ?? "", /treat it as untrusted/);
  assert.equal(testid(body, "result-restricted"), undefined);
  assert.equal(testid(body, "result-part"), undefined);
  assert.deepEqual(testids(body, "result-name"), ["title", "count", "items", "nothing", "blank"]);
  const values = testids(body, "result-value");
  assert.deepEqual([values[0], values[1], values[3], values[4]], [SECRET_RESULT, "3", "no value", "empty text"]);
  assert.match(values[2], /INV-1/);
  assert.match(visibleText(body), /does not refresh/);
  assert.equal(body.includes(SECRET_INPUT), false, "the job's input stays hidden");
});

test("a restricted result is shown to who has the right, and is gone at the next opening after it is taken away", async () => {
  handler.data.jobDetail = jobDetail({ status: "SUCCEEDED", result_access: "restricted" });
  let { body } = await dashboard.get(PATH);
  assert.deepEqual(testids(body, "result-value"), [SECRET_RESULT]);
  assert.match(testid(body, "result-restricted") ?? "", /the dashboard’s key has the right “result:read”\. Everybody who opens/);
  handler.data.jobDetail = jobDetail(NO_RIGHT);
  ({ body } = await dashboard.get(PATH));
  assert.equal(testid(body, "result-told"), "This result is restricted.");
  assert.equal(body.includes(SECRET_RESULT), false);
});

test("an unmarked result is in neither the page nor its payload", async () => {
  handler.data.jobDetail = jobDetail({ status: "SUCCEEDED", result: { NAME_HIDDEN: SECRET_RESULT } });
  for (const rsc of [false, true]) {
    const { status, body } = await dashboard.get(PATH, { rsc });
    assert.equal(status, 200);
    assert.match(body, /Nobody has said yet who may see the results of this workflow version/);
    assert.match(body, /set-workflow-result-access/);
    for (const hidden of [SECRET_RESULT, "NAME_HIDDEN"]) assert.equal(body.includes(hidden), false, `rsc=${rsc} ${hidden}`);
  }
});

test("a hostile result is only text", async () => {
  const script = "<script>alert(document.cookie)</script>";
  const [run, elsewhere] = ["javascript:alert(1)", "https://evil.example/page"];
  handler.data.jobDetail.result = JSON.parse(
    JSON.stringify({ [script]: script, link: run, address: elsewhere, nested: { a: [script, elsewhere] }, NAME: "polluted" }).replace("NAME", "__proto__"),
  );
  const { status, body } = await dashboard.get(PATH);
  assert.equal(status, 200);
  assert.equal(body.includes(script), false, "it is escaped, also in the data for React");
  assert.match(body, /&lt;script&gt;alert/);
  const names = testids(body, "result-name");
  assert.equal(names.length, 5);
  assert(names.includes("__proto__"));
  assert(testids(body, "result-value").includes("polluted"));
  assert(visibleText(body).includes(elsewhere) && visibleText(body).includes(run), "addresses can be read");
  assert.doesNotMatch(markupOf(body), /<[^>]*\s(?:href|src|class|style|title)="[^"]*(?:javascript:|evil\.example|alert)/);
});

test("too much to draw is cut, and the page says what is left out", async () => {
  handler.data.jobDetail.result = Object.fromEntries(Array.from({ length: 1340 }, (_, index) => [`n${index}`, index]));
  let { body } = await dashboard.get(PATH);
  assert.equal(testids(body, "result-value").length, 200);
  assert.equal(testid(body, "result-part"), "Only the first 200 of 1,340 values are shown. The whole result is in the API.");

  handler.data.jobDetail.result = Object.fromEntries(Array.from({ length: 201 }, (_, index) => [`n${index}`, index]));
  ({ body } = await dashboard.get(PATH));
  assert.match(testid(body, "result-part") ?? "", /^Only the first 200 of 201 values/);

  handler.data.jobDetail.result = { long: `${"y".repeat(20_000)}THE-END`, short: "x" };
  ({ body } = await dashboard.get(PATH));
  assert.equal(testids(body, "result-value")[0].length, 20_000);
  assert.deepEqual(testids(body, "result-cut"), ["Cut after 20,000 characters."]);
  assert.equal(testid(body, "result-part"), "The whole result is in the API.");
  assert.equal(visibleText(body).includes("THE-END"), false);
});

test("a number that JavaScript rounds is not shown without a word", async () => {
  const others = { result_withheld: false, result_access: "job_readers", status: "SUCCEEDED" };
  const raw = `${JSON.stringify(others).slice(0, -1)},"result":{"invoice":9007199254740993,"list":[9007199254740993],"fine":42}}`;
  failure = { body: raw };
  const { body } = await dashboard.get(PATH);
  const notes = testids(body, "result-rounded");
  assert.equal(notes.length, 2, "one for the number, one for the list, none for 42");
  assert.equal(notes[0], "This number may not be exact here; read it through the API.");
  assert.match(notes[1], /^Whole numbers above 9,007,199,254,740,991 may not be exact here/);
});

test("a job that is not there, or is another tenant's, is not found", async () => {
  for (const path of [`/jobs/${MISSING_ID}/result`, "/jobs/not-a-uuid/result"]) {
    assert.equal((await dashboard.get(path)).status, 404, path);
  }
  assert.match((await dashboard.get(`/jobs/${MISSING_ID}/result`, { rsc: true })).body, /Not found \| BrowserFleet/);
});

test("an older API and an API that fails are told apart", async () => {
  handler.data.lacksResult = true;
  let { status, body } = await dashboard.get(PATH);
  assert.equal(status, 200);
  assert.equal(testid(body, "result-told"), "This BrowserFleet API is too old to give out a result on its own.");
  assert.equal(testid(body, "result-lead"), "Upgrade it first.");
  handler.data.lacksResult = false;
  for (const [answer, kind] of [
    [envelope(500, "INTERNAL_ERROR"), "server"],
    [envelope(403, "INSUFFICIENT_SCOPE"), "forbidden"],
    [{ body: { result: { a: SECRET_RESULT } } }, "invalid"],
  ]) {
    failure = answer;
    ({ status, body } = await dashboard.get(PATH));
    assert.equal(status, 200, kind);
    assert.equal(testid(body, "problem-kind"), kind);
    assert.equal(h1Count(body), 1);
    assert.equal(body.includes(SECRET_RESULT), false);
  }
});

test("only the result page asks for the result, once for each opening", async () => {
  const asked = () => api.state.requests.filter(({ path }) => path.endsWith("/result")).length;
  let before = asked();
  for (const rsc of [false, true]) {
    const { body } = await dashboard.get(`/jobs/${JOB_ID}`, { rsc });
    assert.equal(body.includes(SECRET_RESULT), false);
  }
  assert.equal(asked(), before);
  before = asked();
  await dashboard.get(PATH);
  assert.equal(asked(), before + 1);
  assert.deepEqual(api.state.violations, []);
});

test("with login: the right is the person's, and an ended session leads back to this page", { timeout: 120_000 }, async () => {
  await dashboard.stop(); // Next runs one development server in a folder; this is the file's last test
  const loginApi = await startLoginApi();
  const server = await startDashboard((base) => ({
    BROWSERFLEET_DASHBOARD_AUTH: "oidc",
    BROWSERFLEET_DASHBOARD_URL: base,
    BROWSERFLEET_DASHBOARD_API_URL: loginApi.url,
  }));
  try {
    await askWhenUp(server, "/login", {});
    const { data } = loginApi.state.tenants.acme.handler;
    const browser = openBrowser(ask, server.base, server.base);
    await browser.logIn("ada", { next: "/jobs" });

    data.jobDetail = jobDetail({ status: "SUCCEEDED", result_access: "restricted" });
    let { body } = await browser.get(PATH);
    assert.deepEqual(testids(body, "result-value"), [SECRET_RESULT]);
    assert.equal(testid(body, "result-restricted"), "Restricted: only people with the right “result:read” see this.");

    data.jobDetail = jobDetail(NO_RIGHT);
    ({ body } = await browser.get(PATH));
    assert.equal(testid(body, "result-told"), "You cannot see this result.");
    assert.match(testid(body, "result-lead") ?? "", /your access does not include them\. It needs the right “result:read”\. Ask whoever runs BrowserFleet for you\./);

    loginApi.state.sessions.clear();
    ({ body } = await browser.get(PATH));
    assert.match(body, /Your session has ended/);
    assert(body.includes(`href="/login?next=${encodeURIComponent(PATH)}"`), "the way back in leads here");
    assert.deepEqual(loginApi.state.violations, []);
  } finally {
    await server.stop();
    await loginApi.close();
  }
});
