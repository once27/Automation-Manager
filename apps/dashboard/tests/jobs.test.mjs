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
  assert.match(body, /<ol class="events( dated)?">/);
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

const ATTEMPT_1 = "55555555-5555-4555-8555-555555555555";
const ATTEMPT_2 = "77777777-7777-4777-8777-777777777777";
const step = (n, seconds, event_type, to_status, attempt_id = null) =>
  event({
    id: `88888888-8888-4888-8888-${String(n).padStart(12, "0")}`,
    event_type,
    attempt_id,
    payload: to_status ? { to_status } : {},
    created_at: new Date(Date.parse("2026-12-15T10:00:00Z") + seconds * 1000).toISOString(),
  });
const failedJob = () => {
  handler.data.jobDetail = jobDetail({ status: "FAILED", attempt_count: 2 });
  handler.data.attempts = [
    attempt({ id: ATTEMPT_1, status: "REJECTED", started_at: null, error_code: "DISPATCH_REJECTED", error_message: "Handed back." }),
    attempt({
      id: ATTEMPT_2,
      attempt_number: 2,
      status: "FAILED",
      started_at: "2026-12-15T10:00:52Z",
      finished_at: "2026-12-15T10:01:40Z",
      error_code: "EXECUTION_ERROR",
      error_message: "The page did not show the table.",
    }),
  ];
  handler.data.events = [
    step(1, 0, "job.queued", "QUEUED"),
    step(2, 20, "job.dispatched", "DISPATCHED", ATTEMPT_1),
    step(3, 40, "job.rejected", "QUEUED", ATTEMPT_1),
    step(4, 50, "job.dispatched", "DISPATCHED", ATTEMPT_2),
    step(5, 52, "job.started", "RUNNING", ATTEMPT_2),
    step(6, 100, "job.failed", "FAILED", ATTEMPT_2),
  ];
};
const chart = (body) => /<div class="track">[\s\S]*?<div class="axis">[\s\S]*?<\/div>/.exec(body)?.[0];

test("a failed job shows its error, the timeline and what each event belonged to", async () => {
  failedJob();
  const { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.match(body, /<h1[^>]*>example\.page_title/);
  assert.equal(testid(body, "job-status"), "FAILED");
  assert.match(testid(body, "callout-title") ?? "", /^EXECUTION_ERROR · attempt 2$/);
  assert.match(testid(body, "callout-message") ?? "", /did not show the table/);
  assert.match(testid(body, "timeline-summary") ?? "", /^1m 40s from submit to failure$/);
  const track = chart(body);
  assert(track, "a timeline is drawn");
  assert.match(track, /never started/);
  assert.match(track, /ran 48 s/);
  for (const [, kind] of track.matchAll(/class="seg ([^"]*)"/g)) {
    assert(["wait", "handoff", "lost", "run", "done", "fail", "stopped"].includes(kind), kind);
  }
  for (const [, style] of track.matchAll(/style="([^"]*)"/g)) assert.match(style, /^left:[\d.]+%;width:[\d.]+%$/);
  assert.equal((body.match(/data-testid="event-attempt"/g) ?? []).length, 5);
  assert.deepEqual(testids(body, "event-error"), ["EXECUTION_ERROR"]);
  assert.equal((body.match(/<pre>/g) ?? []).length, 6, "one payload per event");
});

test("an attempt handed back after the grant is drawn as never started, not as run", async () => {
  handler.data.jobDetail = jobDetail({ status: "QUEUED" });
  handler.data.attempts = [attempt({ id: ATTEMPT_1, status: "REJECTED", started_at: null })];
  handler.data.events = [
    step(1, 0, "job.queued", "QUEUED"),
    step(2, 20, "job.dispatched", "DISPATCHED", ATTEMPT_1),
    step(3, 22, "job.accepted", null, ATTEMPT_1),
    step(4, 22, "job.started", "RUNNING", ATTEMPT_1),
    step(5, 82, "job.rejected", "QUEUED", ATTEMPT_1),
  ];
  const track = chart((await dashboard.get(`/jobs/${JOB_ID}`)).body);
  assert(track, "a timeline is drawn");
  assert.match(track, /never started/);
  assert.doesNotMatch(track, />ran\b|class="seg stopped"/);
});

// The alert's border must be a utility: a rule in the components layer loses to the card's own border colour.
const alertClasses = (body) => /<section[^>]*class="([^"]*\balert\b[^"]*)"/.exec(body)?.[1].split(/\s+/);

test("the callout is loud for a failed job, quiet for an unfinished one and absent after success", async () => {
  handler.data.jobDetail = jobDetail({ status: "RUNNING" });
  let { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.match(testid(body, "callout-title") ?? "", /^Last attempt error: ATTEMPT_CODE/);
  assert.doesNotMatch(body, /class="[^"]*\balert\b/);
  assert.doesNotMatch(body, /\bborder-bad\b/);
  handler.data.jobDetail = jobDetail({ status: "FAILED" });
  ({ body } = await dashboard.get(`/jobs/${JOB_ID}`));
  assert(alertClasses(body)?.includes("border-bad"), "the alert with an error has a red border");
  assert(!alertClasses(body).includes("border-line"));
  handler.data.jobDetail = jobDetail({ status: "SUCCEEDED" });
  ({ body } = await dashboard.get(`/jobs/${JOB_ID}`));
  assert.equal(testid(body, "callout-title"), undefined);
  handler.data.jobDetail = jobDetail({ status: "FAILED", workflow_name: null });
  handler.data.attempts = [];
  ({ body } = await dashboard.get(`/jobs/${JOB_ID}`));
  assert(alertClasses(body)?.includes("border-bad"), "the alert without details has a red border");
  assert(!alertClasses(body).includes("border-line"));
  assert.match(body, /No error details are recorded for this job\./);
  assert.match(body, new RegExp(`<h1[^>]*>Job ${JOB_ID.slice(0, 8)}</h1>`));
});

test("no timeline is drawn from part of the events, and the page says why", async () => {
  handler.data.events = many(201, ({ id }) => ({ ...step(1, 0, "job.queued", "QUEUED"), id }));
  let { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.equal(chart(body), undefined);
  assert.match(testid(body, "no-timeline") ?? "", /more than 200 events/);
  failing = "events";
  ({ body } = await dashboard.get(`/jobs/${JOB_ID}`));
  assert.equal(chart(body), undefined);
  assert.match(testid(body, "no-timeline") ?? "", /could not be loaded/);
});

test("hostile status and event text is escaped and never becomes a class, style or link", async () => {
  const hostile = '"><img src=x onerror=alert(1)>';
  handler.data.jobDetail = jobDetail({ status: hostile });
  handler.data.attempts = [attempt({ status: hostile, error_code: hostile, error_message: hostile })];
  handler.data.events = [
    event({ event_type: hostile, source: hostile, attempt_id: ATTEMPT_1, payload: { to_status: hostile } }),
  ];
  const { status, body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.equal(status, 200);
  const markup = body.replace(/<script[\s\S]*?<\/script>/g, "");
  assert.equal(markup.includes("<img"), false);
  assert.doesNotMatch(markup, /(class|style|href)="[^"]*onerror/);
});

test("the jobs list shows a pill, and each time as an age over the absolute UTC time", async () => {
  const { body } = await dashboard.get("/jobs");
  assert.match(body, /data-slot="badge"[^>]*data-testid="job-status"/);
  assert.match(body, /<time dateTime="2026-12-15T10:00:00Z"/i);
  assert.match(visibleText(body), /2026-12-15 10:00:00 UTC/);
  assert.match(visibleText(body), / ago 2026-12-15/);
});

test("the tab title of a missing job says so, and a detail view reads the job once", async () => {
  const count = () => api.state.requests.filter((request) => request.path === `/api/v1/jobs/${JOB_ID}`).length;
  let before = count();
  const found = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.equal(titleOf(found.body), `Job ${JOB_ID} | BrowserFleet`);
  assert.equal(count() - before, 1, "the title and the page share one request");

  const missing = await dashboard.get(`/jobs/${MISSING_ID}`, { rsc: true });
  assert.match(missing.body, /Not found \| BrowserFleet/);
  assert.doesNotMatch(missing.body, new RegExp(`Job ${MISSING_ID} \\| BrowserFleet`));

  failing = "job";
  before = count();
  const broken = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.equal(titleOf(broken.body), `Job ${JOB_ID} | BrowserFleet`, "another error keeps the id");
  assert.equal(count() - before, 1);
});
