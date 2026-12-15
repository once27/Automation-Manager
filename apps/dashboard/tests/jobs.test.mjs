import assert from "node:assert/strict";
import test from "node:test";
import {
  API_KEY,
  JOB_ID,
  MISSING_ID,
  SECRET_INPUT,
  SECRET_RESULT,
  WORKER_ID,
  attempt,
  envelope,
  event,
  job,
  jobDetail,
  makeHandler,
  many,
  startFakeApi,
} from "./support/fake-api.mjs";
import { startDashboard } from "./support/dashboard.mjs";
import { h1Count, testid, testids, titleOf, visibleText } from "./support/html.mjs";

const handler = makeHandler();
let failing = null; // "list" answers 422; "events" | "attempts" | "job" answer 500
let api;
let dashboard;

const jobs = (count, make = () => ({})) => many(count, ({ id, index }) => job({ ...make(index), id }));

test.before(async () => {
  api = await startFakeApi((url, request) => {
    if (failing === "list" && url.pathname === "/api/v1/jobs") return envelope(422, "VALIDATION_ERROR");
    if (failing && failing !== "list" && url.pathname.endsWith(failing === "job" ? `/jobs/${JOB_ID}` : `/${failing}`)) {
      return envelope(500, "INTERNAL_ERROR", "req-500");
    }
    return handler(url, request);
  });
  dashboard = await startDashboard({
    BROWSERFLEET_DASHBOARD_API_URL: api.url,
    BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
  });
});

test.after(async () => {
  await dashboard.stop();
  await api.close();
});

test.beforeEach(() => {
  failing = null;
  handler.data.jobs = [job()];
  handler.data.attempts = [attempt()];
  handler.data.events = [event()];
  handler.data.jobDetail = jobDetail();
});

const link = (html, text) => new RegExp(`<a[^>]*href="([^"]*)"[^>]*>${text}</a>`).exec(html)?.[1]?.replaceAll("&amp;", "&");

test("the jobs list shows jobs, the oldest-first note and the accessible structure", { timeout: 90_000 }, async () => {
  const { status, body } = await dashboard.get("/jobs");
  assert.equal(status, 200);
  assert.deepEqual(testids(body, "job-status"), ["RUNNING"]);
  assert.match(body, /example\.page_title/);
  assert.match(body, new RegExp(`href="/jobs/${JOB_ID}"`));
  assert.match(body, /oldest first/i);
  assert.equal(api.state.requests.at(-1).search, "?limit=51&offset=0", "one extra row detects a real next page");
  assert.equal(h1Count(body), 1);
  assert.equal(titleOf(body), "Jobs | BrowserFleet");
  assert.match(body, /<caption>Jobs<\/caption>/);
  assert.match(body, /<th scope="col">Status<\/th>/);
  assert.match(body, /class="table-wrap"/);
  assert.match(body, /<nav[^>]*aria-label="Filter jobs by status"/);
  assert.match(body, /<a(?=[^>]*aria-current="page")[^>]*>All<\/a>/);
  assert.doesNotMatch(body, /<a(?=[^>]*aria-current="page")[^>]*>FAILED<\/a>/);
});

test("the status filter marks the active filter and is passed to the API, invalid values are not", async () => {
  const { body } = await dashboard.get("/jobs?status=FAILED&offset=50");
  assert.equal(api.state.requests.at(-1).search, "?status=FAILED&limit=51&offset=50");
  assert.match(body, /<a(?=[^>]*aria-current="page")[^>]*>FAILED<\/a>/);
  assert.doesNotMatch(body, /<a(?=[^>]*aria-current="page")[^>]*>All<\/a>/);
  assert.equal(testid(body, "status-ignored"), undefined, "a valid filter shows no notice");

  await dashboard.get("/jobs?status=NOPE&offset=-3");
  assert.equal(api.state.requests.at(-1).search, "?limit=51&offset=0");

  await dashboard.get("/jobs?status=FAILED%26workflow_id%3Dx&offset=1e3");
  assert.equal(api.state.requests.at(-1).search, "?limit=51&offset=0");
});

test("an unknown status filter is ignored with a visible notice that does not echo it", async () => {
  const { status, body } = await dashboard.get("/jobs?status=%3Cb%3EWEIRD%3C%2Fb%3E");
  assert.equal(status, 200);
  assert.match(testid(body, "status-ignored") ?? "", /not recognised/);
  assert.equal(visibleText(body).includes("WEIRD"), false);
  assert.equal(testid((await dashboard.get("/jobs")).body, "status-ignored"), undefined);
});

test("paging: exactly 50 rows has no next page, 51 rows has one and shows 50", async () => {
  handler.data.jobs = jobs(50);
  let { body } = await dashboard.get("/jobs");
  assert.equal(testids(body, "job-status").length, 50);
  assert.equal(link(body, "Next"), undefined, "no empty last page");
  assert.equal(link(body, "Previous"), undefined);

  handler.data.jobs = jobs(51);
  ({ body } = await dashboard.get("/jobs"));
  assert.equal(testids(body, "job-status").length, 50);
  assert.equal(link(body, "Next"), "/jobs?offset=50");
  assert.equal(link(body, "Previous"), undefined);
});

test("paging: the second page has Previous, and Previous keeps the filter", async () => {
  handler.data.jobs = jobs(120, () => ({ status: "FAILED" }));
  let { body } = await dashboard.get("/jobs?status=FAILED&offset=50");
  assert.equal(link(body, "Previous"), "/jobs?status=FAILED");
  assert.equal(link(body, "Next"), "/jobs?status=FAILED&offset=100");
  ({ body } = await dashboard.get("/jobs?status=FAILED&offset=100"));
  assert.equal(testids(body, "job-status").length, 20);
  assert.equal(link(body, "Next"), undefined);
  assert.equal(link(body, "Previous"), "/jobs?status=FAILED&offset=50");
  ({ body } = await dashboard.get("/jobs?offset=120"));
  assert.match(body, /No jobs match/);
  assert.equal(link(body, "Previous"), "/jobs?offset=70", "an offset past the end still offers a way back");
});

test("an empty list says so", async () => {
  handler.data.jobs = [];
  const { body } = await dashboard.get("/jobs");
  assert.match(body, /No jobs match/);
  assert.equal(testids(body, "job-status").length, 0);
});

test("unknown job states and null fields render as plain text and placeholders", async () => {
  handler.data.jobs = [
    job({ id: "a1", status: "BRAND_NEW_STATE" }),
    job({ id: "a2", status: null, workflow_name: null, attempt_count: null, max_attempts: 3, version: { x: 1 } }),
  ];
  const { status, body } = await dashboard.get("/jobs");
  assert.equal(status, 200);
  assert.deepEqual(testids(body, "job-status"), ["BRAND_NEW_STATE", "—"]);
  assert.doesNotMatch(body, /href="[^"]*BRAND_NEW_STATE/, "an unknown status is never put into a link");
  const text = visibleText(body);
  assert.doesNotMatch(text, /\bnull\b/);
  assert.doesNotMatch(text, /\[object Object\]/);
  assert.match(text, /— \/ 3/);
});

test("an API error on the list keeps the heading and the navigation", async () => {
  failing = "list";
  const { status, body } = await dashboard.get("/jobs");
  assert.equal(status, 200);
  assert.equal(testid(body, "problem-kind"), "server");
  assert.equal(h1Count(body), 1);
  assert.match(body, /<nav[^>]*aria-label="Main"/);
});

test("the job detail shows summary, attempts and events but not input or result", async () => {
  const { status, body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.equal(status, 200);
  assert.equal(testid(body, "job-status"), "RUNNING");
  assert.match(body, /ATTEMPT_CODE/);
  assert.match(body, /attempt failed message/);
  assert.match(body, /job\.status_changed/);
  assert.equal(h1Count(body), 1);
  assert.equal(titleOf(body), `Job ${JOB_ID} | BrowserFleet`);
  assert.match(body, /<caption>Attempts<\/caption>/);
  assert.match(body, /<caption>Events<\/caption>/);
  for (const hidden of [SECRET_INPUT, SECRET_RESULT, "EXECUTION-HIDDEN", "REQUIREMENTS-HIDDEN"]) {
    assert.equal(body.includes(hidden), false, `${hidden} leaked into the HTML`);
  }
  const rsc = await dashboard.get(`/jobs/${JOB_ID}`, { rsc: true });
  for (const hidden of [SECRET_INPUT, SECRET_RESULT, "EXECUTION-HIDDEN", "REQUIREMENTS-HIDDEN"]) {
    assert.equal(rsc.body.includes(hidden), false, `${hidden} leaked into the RSC payload`);
  }
});

test("hidden fields stay hidden even when they are the only surprising data", async () => {
  handler.data.jobDetail = jobDetail({ input: { SECRET_INPUT }, result: SECRET_RESULT, extra_field: "EXTRA-FIELD-VALUE" });
  const { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.equal(body.includes(SECRET_RESULT), false);
  assert.equal(body.includes("EXTRA-FIELD-VALUE"), false);
});

test("event payload text is escaped, never rendered as HTML", async () => {
  const { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.equal(body.includes("<script>alert('x')</script>"), false);
  assert.match(body, /&lt;script&gt;/);
});

test("a job whose fields are objects or null renders with placeholders, not a crash", async () => {
  handler.data.jobDetail = jobDetail({ version: { evil: true }, attempt_count: null, workflow_name: null, status: null });
  handler.data.attempts = [attempt({ worker_id: { x: 1 }, attempt_number: null, status: { y: 1 } })];
  handler.data.events = [event({ event_type: null, source: { z: 1 }, payload: "text", created_at: null })];
  const { status, body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.equal(status, 200);
  assert.equal(h1Count(body), 1);
  assert.match(body, /<nav[^>]*aria-label="Main"/);
  const text = visibleText(body);
  assert.doesNotMatch(text, /\bnull\b/);
  assert.doesNotMatch(text, /\[object Object\]/);
});

test("events and attempts ask for one extra row and say when more exist", async () => {
  handler.data.events = many(201, ({ id }) => event({ id }));
  handler.data.attempts = many(201, ({ id, index }) => attempt({ id, attempt_number: index + 1 }));
  let { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  const searches = api.state.requests.slice(-3).map((request) => request.search);
  assert(searches.includes("?limit=201"), `expected limit=201, saw ${searches}`);
  assert.match(testid(body, "events-truncated") ?? "", /first 200 events/);
  assert.match(testid(body, "attempts-truncated") ?? "", /first 200 attempts/);
  assert.equal((body.match(/<pre>/g) ?? []).length, 200, "only the first 200 events are rendered");

  handler.data.events = many(200, ({ id }) => event({ id }));
  handler.data.attempts = many(200, ({ id, index }) => attempt({ id, attempt_number: index + 1 }));
  ({ body } = await dashboard.get(`/jobs/${JOB_ID}`));
  assert.equal(testid(body, "events-truncated"), undefined, "exactly 200 is complete");
  assert.equal(testid(body, "attempts-truncated"), undefined);
});

test("when events fail the job and attempts are still shown", async () => {
  failing = "events";
  const { status, body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.equal(status, 200);
  assert.equal(testid(body, "job-status"), "RUNNING");
  assert.match(body, /ATTEMPT_CODE/);
  assert.equal(testid(body, "problem-kind"), "server");
  assert.match(body, /req-500/);
  assert.equal(h1Count(body), 1);
});

test("when attempts fail the job and events are still shown", async () => {
  failing = "attempts";
  const { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.equal(testid(body, "job-status"), "RUNNING");
  assert.match(body, /job\.status_changed/);
  assert.equal(testid(body, "problem-kind"), "server");
});

test("when the job itself fails the page keeps a heading and the navigation", async () => {
  failing = "job";
  const { status, body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.equal(status, 200);
  assert.equal(testid(body, "problem-kind"), "server");
  assert.equal(h1Count(body), 1);
  assert.match(body, /<nav[^>]*aria-label="Main"/);
});

test("a missing job and a malformed id give a not-found page", async () => {
  // The heading of this page is checked against the production build (build.test.mjs): in `next dev` a
  // notFound() thrown by a page is answered with an empty error shell that the browser fills in.
  const missing = await dashboard.get(`/jobs/${MISSING_ID}`);
  assert.equal(missing.status, 404);
  const before = api.state.requests.length;
  const malformed = await dashboard.get("/jobs/..%2Fworkers");
  assert.equal(malformed.status, 404);
  assert.equal(api.state.requests.length, before);
});

test("attempts link to the worker", async () => {
  const { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.match(body, new RegExp(`href="/workers/${WORKER_ID}"`));
});

test("only authenticated GET requests were sent", () => {
  assert(api.state.requests.length > 0, "the assertion below would be vacuous without requests");
  assert.deepEqual(api.state.violations, []);
});

test("an attempt with an empty start time or a code but no message renders cleanly", async () => {
  handler.data.attempts = [
    attempt({ id: "a-1", started_at: "", error_code: "E_ONLY", error_message: null }),
    attempt({ id: "a-2", started_at: "   ", error_code: "E_BLANK", error_message: "  " }),
  ];
  const { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.equal((body.match(/<td>not started<\/td>/g) ?? []).length, 2, "an empty or blank start time reads not started");
  assert.match(body, /<td>E_ONLY<\/td>/);
  assert.match(body, /<td>E_BLANK<\/td>/);
  assert.doesNotMatch(body, /E_ONLY: |E_BLANK: /);
});

test("missing job values carry a visually hidden text alternative", async () => {
  handler.data.jobs = [job({ id: "m1", status: null, attempt_count: null })];
  const { body } = await dashboard.get("/jobs");
  assert.match(body, /<span aria-hidden="true">—<\/span><span class="visually-hidden">not available<\/span>/);
});
