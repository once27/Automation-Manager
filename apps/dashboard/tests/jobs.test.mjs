import assert from "node:assert/strict";
import test from "node:test";
import {
  API_KEY,
  JOB_ID,
  MISSING_ID,
  SECRET_INPUT,
  SECRET_RESULT,
  WORKER_ID,
  artifact,
  attempt,
  envelope,
  event,
  job,
  jobDetail,
  makeHandler,
  many,
  secondsAgo,
  startFakeApi,
} from "./support/fake-api.mjs";
import { startDashboard } from "./support/dashboard.mjs";
import { h1Count, testid, testids, titleOf, visibleText } from "./support/html.mjs";

const handler = makeHandler();
let failing = null; // "list" answers 422; "events" | "attempts" | "artifacts" | "job" answer 500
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
  handler.data.ignoresOrder = false;
  handler.data.jobs = [job()];
  handler.data.attempts = [attempt()];
  handler.data.events = [event()];
  handler.data.artifacts = [];
  handler.data.jobDetail = jobDetail();
});

const link = (html, text) => new RegExp(`<a[^>]*href="([^"]*)"[^>]*>${text}</a>`).exec(html)?.[1]?.replaceAll("&amp;", "&");

/** The link of one state above the list; its number may stand behind the word. */
const filterLink = (html, word) => new RegExp(`<a[^>]*href="([^"]*)"[^>]*>${word}<`).exec(html)?.[1]?.replaceAll("&amp;", "&");
/** The class that colours the state of the job. */
const stateClass = (html, id = "job-status") => new RegExp(`class="job-state ([^"]*)" data-testid="${id}"`).exec(html)?.[1];

test("the jobs list shows jobs, the newest-first note and the accessible structure", { timeout: 90_000 }, async () => {
  const { status, body } = await dashboard.get("/jobs");
  assert.equal(status, 200);
  assert.deepEqual(testids(body, "job-status"), ["Running"]);
  assert.match(body, /example\.page_title/);
  assert.match(body, new RegExp(`href="/jobs/${JOB_ID}"`));
  assert.match(visibleText(body), /Newest first\./);
  assert.equal(listSearch(), "?limit=51&offset=0&order=newest", "one extra row detects a real next page");
  assert.equal(h1Count(body), 1);
  assert.equal(titleOf(body), "Jobs | BrowserFleet");
  assert.match(body, /<caption class="visually-hidden">Jobs<\/caption>/);
  assert.match(body, /<th scope="col">Status<\/th>/);
  assert.match(body, /<nav[^>]*aria-label="Filter jobs by status"/);
  assert.match(body, /<a(?=[^>]*aria-current="page")[^>]*>All</);
  assert.doesNotMatch(body, /<a(?=[^>]*aria-current="page")[^>]*>Failed</);
});

test("the status filter marks the active filter and is passed to the API, invalid values are not", async () => {
  const { body } = await dashboard.get("/jobs?status=FAILED&offset=50");
  assert.equal(listSearch(), "?status=FAILED&limit=51&offset=50&order=newest");
  assert.match(body, /<a(?=[^>]*aria-current="page")[^>]*>Failed</);
  assert.doesNotMatch(body, /<a(?=[^>]*aria-current="page")[^>]*>All</);
  assert.equal(testid(body, "status-ignored"), undefined, "a valid filter shows no notice");

  await dashboard.get("/jobs?status=NOPE&offset=-3");
  assert.equal(listSearch(), "?limit=51&offset=0&order=newest");

  await dashboard.get("/jobs?status=FAILED%26workflow_id%3Dx&offset=1e3");
  assert.equal(listSearch(), "?limit=51&offset=0&order=newest");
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
  assert.match(body, /No jobs on this page/);
  assert.doesNotMatch(body, /There are no jobs here now/, "earlier pages can have some");
  assert.equal(link(body, "Previous"), "/jobs?offset=70", "an offset past the end still offers a way back");
});

test("an empty list says how jobs get there, and one that is only filtered leads to all jobs", async () => {
  handler.data.jobs = [];
  let { body } = await dashboard.get("/jobs");
  assert.match(body, /There are no jobs here now/);
  assert.doesNotMatch(body, /No jobs match/);
  assert.match(testid(body, "no-jobs") ?? "", /through the API \(POST \/api\/v1\/jobs\).*“job:write”/);
  assert.equal(testids(body, "job-status").length, 0);
  assert.equal(testid(body, "columns-note"), undefined, "nothing to explain");
  ({ body } = await dashboard.get("/jobs?status=FAILED"));
  assert.match(body, /No jobs match/);
  assert.doesNotMatch(body, /There are no jobs here now/);
  assert.equal(link(body, "Show all jobs"), "/jobs");
});

test("unknown job states and null fields render as plain text and placeholders", async () => {
  handler.data.jobs = [
    job({ id: "a1", status: "BRAND_NEW_STATE" }),
    job({ id: "a2", status: null, workflow_name: null, attempt_count: null, max_attempts: 3, version: { x: 1 } }),
  ];
  const { status, body } = await dashboard.get("/jobs");
  assert.equal(status, 200);
  assert.deepEqual(testids(body, "job-status"), ["—", "BRAND_NEW_STATE"]);
  assert.doesNotMatch(body, /href="[^"]*BRAND_NEW_STATE/, "an unknown status is never put into a link");
  const text = visibleText(body);
  assert.doesNotMatch(text, /\bnull\b/);
  assert.doesNotMatch(text, /\[object Object\]/);
  assert.match(text, /— of 3/);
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
  assert.equal(testid(body, "job-status"), "Running");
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
  const before = api.state.requests.length;
  let { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  const searches = api.state.requests.slice(before).filter((request) => request.path.endsWith("/events")).map((request) => request.search);
  assert(searches.includes("?limit=201"), `expected limit=201, saw ${searches}`);
  assert.match(testid(body, "events-truncated") ?? "", /^Showing events 1 to 200; more exist/);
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
  assert.equal(testid(body, "job-status"), "Running");
  assert.match(body, /ATTEMPT_CODE/);
  assert.equal(testid(body, "problem-kind"), "server");
  assert.match(body, /<details(?=[^>]*class="tech)[^>]* open=""/, "a problem is not hidden in the closed part");
  assert.match(body, /req-500/);
  assert.equal(h1Count(body), 1);
});

test("when attempts fail the job and events are still shown", async () => {
  failing = "attempts";
  const { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.equal(testid(body, "job-status"), "Running");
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
const chart = (body) => /<ol class="strip"[\s\S]*?<\/ol>/.exec(body)?.[0];

test("a failed job shows its error, the timeline and what each event belonged to", async () => {
  failedJob();
  const { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.match(body, /<h1(?=[^>]*data-testid="told")/, "the reason is the headline");
  assert.equal(testid(body, "job-status"), "Failed");
  assert.equal(testid(body, "told"), "The run failed before the worker reported that the browser was ready.");
  assert.equal(testid(body, "reported-code"), "EXECUTION_ERROR");
  assert.match(testid(body, "reported-message") ?? "", /did not show the table/);
  assert.match(testid(body, "job-times") ?? "", /^finished \d+ (d|h|min|s) ago · ran for 48 s$/);
  assert.match(visibleText(body), /Attempt 2 waited 10 s and then ran for 48 s on worker-one \./);
  assert.equal(testids(body, "no-steps").length, 0);
  assert.equal((body.match(/data-testid="step"/g) ?? []).length, 3);
  assert.match(testid(body, "technical") ?? "", /^Technical details: attempts table, 6 events/);
  assert.doesNotMatch(body, /<details[^>]* open/, "everything raw is closed");
  assert.match(testid(body, "timeline-summary") ?? "", /^1m 40s from submit to failure$/);
  const track = chart(body);
  assert(track, "a timeline is drawn");
  assert.deepEqual([...track.matchAll(/title="([^"]*)"/g)].map(([, title]) => title), [
    "waited 20 s",
    "attempt 1: never started, 20 s",
    "waited 10 s",
    "attempt 2: handed over in 2 s",
    "attempt 2: ran 48 s",
  ]);
  assert.deepEqual([...track.matchAll(/class="seg ([^"]*)"/g)].map(([, kind]) => kind), ["wait", "lost", "wait", "handoff", "run end-bad"]);
  for (const [, style] of track.matchAll(/style="([^"]*)"/g)) assert.match(style, /^width:[\d.]+%$/);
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
  assert.doesNotMatch(track, /\bran\b|class="seg run/);
});

test("a failed job is told in red, one that succeeded has a green dot, and one that goes on is quiet", async () => {
  handler.data.jobDetail = jobDetail({ status: "RUNNING" });
  let { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.equal(testid(body, "told"), "The job is running.");
  assert.equal(testid(body, "reported-code"), "ATTEMPT_CODE");
  assert.match(visibleText(body), /An earlier attempt did not work/);
  assert.equal(stateClass(body), "job-going");
  handler.data.jobDetail = jobDetail({ status: "FAILED" });
  ({ body } = await dashboard.get(`/jobs/${JOB_ID}`));
  assert.equal(stateClass(body), "job-bad");
  handler.data.jobDetail = jobDetail({ status: "SUCCEEDED" });
  ({ body } = await dashboard.get(`/jobs/${JOB_ID}`));
  assert.equal(testid(body, "told"), "The workflow finished and returned a result.");
  assert.equal(testid(body, "reported-code"), undefined);
  assert.equal(stateClass(body), "job-good");
  assert.match(body, /<h2>Result<\/h2>/);
  assert.equal(testid(body, "result-note"), "Nobody has said yet who may see this workflow’s results.");
  assert.equal(link(body, "Show the result"), undefined, "no button for a result that is not shown");
  handler.data.jobDetail = jobDetail({ status: "FAILED", workflow_name: null });
  handler.data.attempts = [];
  ({ body } = await dashboard.get(`/jobs/${JOB_ID}`));
  assert.equal(stateClass(body), "job-bad");
  assert.match(body, /No error details are recorded for this job\./);
  assert.match(body, new RegExp(`<span>Job ${JOB_ID.slice(0, 8)}</span>`));
});

test("a job that ran out of time is amber everywhere, not red as a failed one", async () => {
  failedJob();
  handler.data.jobDetail = jobDetail({ status: "TIMED_OUT", attempt_count: 2 });
  Object.assign(handler.data.attempts[1], { status: "TIMED_OUT", error_code: "JOB_TIMEOUT" });
  handler.data.events[5] = step(6, 100, "job.timed_out", "TIMED_OUT", ATTEMPT_2);
  const report = (await dashboard.get(`/jobs/${JOB_ID}`)).body;
  assert.equal(testid(report, "job-status"), "Timed out");
  assert.equal(stateClass(report), "job-late");
  assert.match(chart(report), /class="seg run end-late"/);
  assert.match(report, /<li class="late"/, "in the log of events too");
  assert.doesNotMatch(report, /class="job-state job-bad"|<li class="bad"/);

  handler.data.jobs = [job({ status: "TIMED_OUT", last_run_duration_ms: 5000, last_error_code: "JOB_TIMEOUT" })];
  const list = (await dashboard.get("/jobs")).body;
  assert.equal(stateClass(list), "job-late");
  assert.equal(stateClass(list, "pane-status"), "job-late");
});

test("the last worker is named, and its short id stands in when the name cannot be read", async () => {
  failedJob();
  handler.data.attempts[1].worker_id = MISSING_ID;
  const { status, body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.equal(status, 200);
  assert.match(body, new RegExp(`<a[^>]*href="/workers/${MISSING_ID}"[^>]*>${MISSING_ID.slice(0, 8)}</a>`));
  assert.equal(testid(body, "problem-kind"), undefined);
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

test("the jobs list shows a state as a word with a dot, and each time as an age over the absolute UTC time", async () => {
  const { body } = await dashboard.get("/jobs");
  assert.equal(stateClass(body), "job-going");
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

test("the list says how long each job ran and why it failed, and no more than the API gives", async () => {
  const ended = (id, status, ms, code, change = {}) => job({ id, status, last_run_duration_ms: ms, last_error_code: code, ...change });
  handler.data.jobs = [
    ended("done", "SUCCEEDED", 14000, null),
    ended("quick", "FAILED", 400, "WORKFLOW_ERROR"),
    ended("lost", "FAILED", null, "WORKER_LOST"),
    ended("never", "CANCELLED", null, null, { attempt_count: 0 }),
    ended("odd", "FAILED", -5, "<b>BRAND_NEW_CODE</b>"),
    ended("late", "TIMED_OUT", null, "DEADLINE_PASSED"),
    ended("later", "TIMED_OUT", 5000, "DEADLINE_PASSED", { attempt_count: 2 }),
    job({ id: "now", run_started_at: secondsAgo(125) }),
    job({ id: "waits", status: "RETRY_PENDING", attempt_count: 4 }),
  ];
  const { body } = await dashboard.get("/jobs");
  assert.deepEqual(testids(body, "ran-for").reverse(), ["14 s", "&lt; 1 s", "not known", "never ran", "—", "—", "5 s", testids(body, "ran-for")[1], "—"]);
  assert.match(testids(body, "ran-for")[1], /^running for 2m \ds$/);
  assert.deepEqual(testids(body, "failure-reason").reverse(), [
    "The workflow reported a failure.",
    "Its worker stopped answering.",
    "The run ended with an error this page does not know.",
    "Its deadline passed before it could start.",
    "Its deadline passed before its last attempt began.",
  ]);
  const text = visibleText(body);
  assert.match(text, /attempts: 4 of 3 ?, not all began/);
  assert.match(testid(body, "columns-note"), /given to a worker, also when it did not begin there; the second is how many runs may begin\. The reason is that of the job(&#x27;|')s last attempt/);
  assert.equal(text.split("not all began").length, 2);
  assert.equal(body.includes("BRAND_NEW_CODE"), false);
});

test("an older API without the last run gives placeholders, not a reason or a time", async () => {
  handler.data.jobs = [
    job({ id: "f", status: "FAILED" }),
    job({ id: "r", status: "RUNNING" }),
    job({ id: "s", status: "SUCCEEDED" }),
  ];
  const { body } = await dashboard.get("/jobs");
  assert.deepEqual(testids(body, "ran-for"), ["—", "—", "—"]);
  assert.deepEqual(testids(body, "failure-reason"), []);
});

const FAMILY = "33333333-3333-4333-8333-333333333333";
const OTHER_FAMILY = "12121212-1212-4212-8212-121212121212";
const listSearch = () => api.state.requests.filter((request) => request.path === "/api/v1/jobs").at(-1).search;

test("a queued job says why it waits, on the list and on its page, under fixed labels", async () => {
  handler.data.jobs = [
    job({ id: "q1", status: "QUEUED", scheduling_reason: "NO_FREE_CAPACITY" }),
    job({ id: "q2", status: "QUEUED", scheduling_reason: "<b>SOMETHING_NEW</b>" }),
    job({ id: "q3", status: "QUEUED", scheduling_reason: null }),
    job({ id: "r1", status: "RUNNING", scheduling_reason: "NO_WORKER_ONLINE" }),
  ];
  const { body } = await dashboard.get("/jobs");
  assert.deepEqual(testids(body, "waiting-reason"), ["Not checked yet", "Other reason", "No free capacity"]);
  assert.equal(visibleText(body).includes("SOMETHING_NEW"), false);

  handler.data.jobDetail = jobDetail({ status: "QUEUED", scheduling_reason: "WORKFLOW_DISABLED" });
  assert.deepEqual(testids((await dashboard.get(`/jobs/${JOB_ID}`)).body, "waiting-reason"), ["Workflow disabled"]);
  handler.data.jobDetail = jobDetail({ status: "RUNNING", scheduling_reason: "WORKFLOW_DISABLED" });
  assert.equal(testid((await dashboard.get(`/jobs/${JOB_ID}`)).body, "waiting-reason"), undefined);
});

test("the list is filtered by a workflow family, and the filter is kept with status and paging", async () => {
  let { body } = await dashboard.get("/jobs");
  assert.deepEqual(listedIds(body), [JOB_ID], "the name leads to the job, its page to the filter");
  assert.equal(testid(body, "workflow-filter"), undefined);

  handler.data.jobs = [
    ...jobs(120, () => ({ status: "FAILED" })),
    job({ id: "other", status: "FAILED", workflow_family_id: OTHER_FAMILY, workflow_name: "other.flow" }),
  ];
  ({ body } = await dashboard.get(`/jobs?status=FAILED&workflow_id=${FAMILY}&offset=50`));
  assert.equal(listSearch(), `?status=FAILED&workflow_id=${FAMILY}&limit=51&offset=50&order=newest`);
  assert.equal(body.includes("other.flow"), false);
  assert.equal(testid(body, "workflow-filter"), "Workflow: example.page_title");
  assert.equal(link(body, "Clear"), "/jobs?status=FAILED");
  assert.equal(filterLink(body, "All"), `/jobs?workflow_id=${FAMILY}`);
  assert.equal(filterLink(body, "Waiting"), `/jobs?status=QUEUED&workflow_id=${FAMILY}`);
  assert.equal(link(body, "Previous"), `/jobs?status=FAILED&workflow_id=${FAMILY}`);
  assert.equal(link(body, "Next"), `/jobs?status=FAILED&workflow_id=${FAMILY}&offset=100`);
});

test("an uppercase workflow id is sent and matched in lowercase", async () => {
  const family = "abcdefab-cdef-4abc-8def-abcdefabcdef";
  handler.data.jobs = [job({ workflow_family_id: family })];
  const { body } = await dashboard.get(`/jobs?workflow_id=${family.toUpperCase()}`);
  assert.equal(listSearch(), `?workflow_id=${family}&limit=51&offset=0&order=newest`);
  assert.equal(testid(body, "workflow-filter"), "Workflow: example.page_title");
});

test("a workflow with no jobs here, such as another tenant's, is an empty filtered list", async () => {
  const { body } = await dashboard.get(`/jobs?workflow_id=${OTHER_FAMILY}`);
  assert.match(body, /No jobs match/);
  assert.equal(testid(body, "workflow-filter"), "Workflow: 12121212");
  assert.equal(link(body, "Clear"), "/jobs");
});

test("a malformed workflow id is not sent, and the notice does not echo it", async () => {
  for (const query of ["workflow_id=%3Cb%3EWEIRD%3C%2Fb%3E", `workflow_id=${FAMILY}x`, `workflow_id=${FAMILY}&workflow_id=${FAMILY}`]) {
    const { status, body } = await dashboard.get(`/jobs?${query}`);
    assert.equal(status, 200);
    assert.equal(listSearch(), "?limit=51&offset=0&order=newest", query);
    assert.match(testid(body, "workflow-ignored") ?? "", /not recognised/, query);
    assert.equal(testid(body, "workflow-filter"), undefined);
    assert.equal(visibleText(body).includes("WEIRD"), false);
  }
  assert.equal(testid((await dashboard.get("/jobs")).body, "workflow-ignored"), undefined);
});

/** `count` jobs created a minute apart, oldest first: the order the API lists them in by default. */
const minutesApart = (count, make = () => ({})) =>
  jobs(count, (index) => ({ created_at: new Date(Date.UTC(2026, 11, 15, 10, index)).toISOString(), ...make(index) }));
// The links that lead from a row to the report, on a narrow window.
const listedIds = (html) => [...html.matchAll(/<a(?=[^>]*class="jobs-open")[^>]*href="\/jobs\/([^"?]+)"/g)].map((match) => match[1]);
const ids = (items) => items.map(({ id }) => id);
const OLDER_API = "Oldest first: this API version cannot list the newest first. Upgrade the API.";

test("the jobs list shows the newest job first and says so", async () => {
  handler.data.jobs = minutesApart(3);
  const { body } = await dashboard.get("/jobs");
  assert.deepEqual(listedIds(body), ids(handler.data.jobs).reverse());
  assert.match(visibleText(body), /Newest first\./);
  assert.equal(testid(body, "order-unsupported"), undefined);
});

test("paging goes from the newest jobs to the oldest", async () => {
  handler.data.jobs = minutesApart(60);
  const newestFirst = ids(handler.data.jobs).reverse();
  let { body } = await dashboard.get("/jobs");
  assert.deepEqual(listedIds(body), newestFirst.slice(0, 50));
  assert.equal(link(body, "Next"), "/jobs?offset=50", "the order is fixed, so it is not in the address");
  ({ body } = await dashboard.get("/jobs?offset=50"));
  assert.equal(listSearch(), "?limit=51&offset=50&order=newest");
  assert.deepEqual(listedIds(body), newestFirst.slice(50), "the last page holds the 10 oldest");
  assert.match(visibleText(body), /Newest first\./);
  assert.equal(testid(body, "order-unsupported"), undefined);
});

test("an older API that ignores the order still shows its jobs, with a message instead of a false claim", async () => {
  handler.data.ignoresOrder = true;
  handler.data.jobs = minutesApart(3, () => ({ status: "FAILED" }));
  let { status, body } = await dashboard.get("/jobs?status=FAILED");
  assert.equal(status, 200);
  assert.deepEqual(listedIds(body), ids(handler.data.jobs), "the rows are kept, in the order the API gave");
  assert.equal(testid(body, "order-unsupported"), OLDER_API);
  assert.match(body, /<span(?=[^>]*data-testid="order-unsupported")[^>]*role="status"/);
  assert.doesNotMatch(visibleText(body), /Newest first/);
  assert.match(visibleText(body), /Only this state: Failed\./);

  // Only the extra row, which is not shown, is newer than the rest.
  handler.data.jobs = minutesApart(51, (index) => (index < 50 ? { created_at: "2026-12-15T10:00:00Z" } : {}));
  ({ status, body } = await dashboard.get("/jobs"));
  assert.equal(status, 200);
  assert.equal(listedIds(body).length, 50);
  assert.equal(testid(body, "order-unsupported"), OLDER_API);
});

test("times that do not prove the order show no message about the API", async () => {
  handler.data.ignoresOrder = true;
  const early = "2026-12-15T10:00:00Z";
  const late = "2026-12-15T10:05:00Z";
  const cases = {
    equal: [early, early],
    "both missing": [null, null],
    "first missing": [null, late],
    "last missing": [early, null],
    "field absent": [undefined, undefined],
    "first invalid": ["not a time", late],
    "last invalid": [early, "2026-99-99T10:00:00Z"],
    "one row": [early],
    "no rows": [],
  };
  for (const [name, times] of Object.entries(cases)) {
    handler.data.jobs = jobs(times.length, (index) => ({ created_at: times[index] }));
    const { status, body } = await dashboard.get("/jobs");
    assert.equal(status, 200, name);
    assert.deepEqual(listedIds(body), ids(handler.data.jobs), name);
    assert.equal(testid(body, "order-unsupported"), undefined, name);
    if (times.length > 0) assert.match(visibleText(body), /Newest first\./, name);
    else assert.doesNotMatch(visibleText(body), /first:|Upgrade/, name);
  }
});

test("the fake API orders jobs like the real one, and like an older one on request", () => {
  const ask = (query) => handler(new URL(`http://fake/api/v1/jobs?${query}`));
  handler.data.jobs = minutesApart(4, (index) => ({ status: index === 1 ? "FAILED" : "RUNNING" }));
  const [a, b, c, d] = ids(handler.data.jobs);
  assert.deepEqual(ids(ask("").body.items), [a, b, c, d]);
  assert.deepEqual(ids(ask("order=oldest").body.items), [a, b, c, d]);
  assert.deepEqual(ids(ask("order=newest").body.items), [d, c, b, a]);
  assert.deepEqual(ids(ask("order=newest&status=RUNNING&limit=2&offset=1").body.items), [c, a], "filter, order, then page");
  assert.deepEqual(ids(handler.data.jobs), [a, b, c, d], "the dataset itself is not reordered");
  for (const value of ["NEWEST", "desc", ""]) assert.equal(ask(`order=${value}`).status, 422, value);
  handler.data.ignoresOrder = true;
  assert.deepEqual(ids(ask("order=newest").body.items), [a, b, c, d]);
  assert.deepEqual(ids(ask("order=desc").body.items), [a, b, c, d]);
});

test("a family id that is not a UUID never becomes a link, and the detail page links the workflow", async () => {
  handler.data.jobs = [job({ workflow_family_id: '"><script>' })];
  assert.doesNotMatch((await dashboard.get("/jobs")).body, /href="[^"]*script/);
  assert.equal(link((await dashboard.get(`/jobs/${JOB_ID}`)).body, "example.page_title"), `/jobs?workflow_id=${FAMILY}`);
});

test("the attempts table shows how long each attempt ran, and a placeholder when it cannot", async () => {
  handler.data.attempts = [
    attempt({ id: "d-1", started_at: "2026-12-15T10:00:00Z", finished_at: "2026-12-15T10:04:12Z" }),
    attempt({ id: "d-2", attempt_number: 2, started_at: "2026-12-15T10:05:00Z", finished_at: null }),
    attempt({ id: "d-3", attempt_number: 3, started_at: null, finished_at: "2026-12-15T10:06:00Z" }),
    attempt({ id: "d-4", attempt_number: 4, started_at: "2026-12-15T10:07:00Z", finished_at: "2026-12-15T10:06:00Z" }),
    // Two clocks: the worker's start and the database's end.
    attempt({ id: "d-5", attempt_number: 5, status: "LOST", started_at: "2026-12-15T10:08:00Z", finished_at: "2026-12-15T10:09:00Z" }),
  ];
  const { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.match(body, /<th scope="col">Duration<\/th>/);
  const cells = [...body.matchAll(/<td data-testid="attempt-duration">([\s\S]*?)<\/td>/g)].map((match) => visibleText(match[1]).trim());
  assert.deepEqual(cells, ["4m 12s", "—", "—", "—", "not known"]);
  assert.doesNotMatch(visibleText(body), /NaN/);
});

const eventRows = (count) => many(count, ({ id, index }) => event({ id, event_type: `job.step_${index}` }));
const eventSearch = () => api.state.requests.filter((request) => request.path.endsWith("/events")).at(-1).search;

test("events past 200 are paged, and only the first page can draw a timeline", async () => {
  handler.data.events = eventRows(250);
  let { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.equal(eventSearch(), "?limit=201");
  assert.equal(link(body, "Next"), `/jobs/${JOB_ID}?events=200`);
  assert.equal(link(body, "Previous"), undefined);

  ({ body } = await dashboard.get(`/jobs/${JOB_ID}?events=200`));
  assert.equal(eventSearch(), "?limit=201&offset=200");
  assert.equal((body.match(/<pre>/g) ?? []).length, 50);
  assert.match(body, /job\.step_200</);
  assert.equal(testid(body, "events-truncated"), "Showing events 201 to 250.");
  assert.equal(link(body, "Previous"), `/jobs/${JOB_ID}`);
  assert.equal(link(body, "Next"), undefined);
  assert.equal(chart(body), undefined);
  assert.match(testid(body, "no-timeline") ?? "", /first page of events/);
});

test("a later event page draws no timeline even when the job has few events", async () => {
  failedJob();
  const { body } = await dashboard.get(`/jobs/${JOB_ID}?events=2`);
  assert.equal(chart(body), undefined);
  assert.equal(testid(body, "timeline-summary"), undefined);
  assert.match(testid(body, "no-steps") ?? "", /first page of events/);
  assert.match(body, /<details(?=[^>]*class="tech)[^>]* open=""/, "the events that were asked for are in view");
  assert.match(testid(body, "no-timeline") ?? "", /first page of events/);
});

test("an event offset past the end is an empty page with a way back, and junk is the first page", async () => {
  handler.data.events = eventRows(3);
  let { body } = await dashboard.get(`/jobs/${JOB_ID}?events=400`);
  assert.match(body, /No events on this page\./);
  assert.doesNotMatch(body, /No events yet/);
  assert.equal(link(body, "Previous"), `/jobs/${JOB_ID}?events=200`);
  assert.equal(testid(body, "events-truncated"), undefined);

  for (const junk of ["-1", "1e3", "200%26limit%3D5", "abc"]) {
    ({ body } = await dashboard.get(`/jobs/${JOB_ID}?events=${junk}`));
    assert.equal(eventSearch(), "?limit=201", junk);
    assert.equal(link(body, "Previous"), undefined);
  }
});

const artifactTable = (body) => /<caption>Artifacts<\/caption>[\s\S]*?<\/table>/.exec(body)?.[0];

test("the job page lists each artifact's type, size, checksum and time, and asks for no link to its content", async () => {
  handler.data.artifacts = [
    artifact({ object_key: "OBJECT-KEY-HIDDEN", url: "https://storage.invalid/URL-HIDDEN" }),
    artifact({ id: "a-2", artifact_type: '"><img src=x>', size_bytes: 12, checksum: null, created_at: null }),
  ];
  const before = api.state.requests.length;
  const { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  const table = artifactTable(body);
  assert(table, "an artifacts table is drawn");
  const text = visibleText(table);
  for (const shown of ["screenshot", "47.1 KiB", "9f2c".repeat(16), "2026-12-15 10:00:04 UTC", "12 B"]) {
    assert(text.includes(shown), shown);
  }
  assert.doesNotMatch(table, /<img/);
  assert.deepEqual([...table.matchAll(/<a [^>]*href="([^"]*)"/g)].map((found) => found[1]), [
    `/jobs/${JOB_ID}/files/${artifact().id}`,
  ], "only a known kind of file can be opened");
  assert.doesNotMatch(text, /\bnull\b/);
  for (const hidden of ["OBJECT-KEY-HIDDEN", "URL-HIDDEN", "image/png"]) assert.equal(body.includes(hidden), false, hidden);
  const paths = api.state.requests.slice(before).map((request) => request.path);
  assert(paths.includes(`/api/v1/jobs/${JOB_ID}/artifacts`));
  assert.equal(paths.filter((path) => /download-url|^\/api\/v1\/artifacts/.test(path)).length, 0);
});

const LOG_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const TRACE_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";

test("a failed job shows its newest screenshot, log and recording", async () => {
  const second = attempt({ id: "55555555-5555-4555-8555-000000000002", attempt_number: 2, status: "FAILED" });
  const newer = { id: "dddddddd-dddd-4ddd-8ddd-dddddddddddd", attempt_id: second.id };
  handler.data.jobDetail = jobDetail({ status: "FAILED", attempt_count: 2 });
  handler.data.attempts = [attempt({ status: "FAILED" }), second];
  handler.data.artifacts = [
    artifact(),
    artifact({ id: LOG_ID, artifact_type: "log" }),
    artifact({ id: TRACE_ID, artifact_type: "trace", size_bytes: 3 * 1024 ** 2 }),
    artifact(newer),
  ];
  const { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  const text = visibleText(body);
  const shown = `/jobs/${JOB_ID}/files/${newer.id}`;
  assert.match(body, /aria-label="What the browser showed"/);
  assert.match(text, /Screenshot at the moment of the failure, attempt 2\./);
  assert.match(text, /3\.0 MiB · attempt 1\. Can hold passwords and cookies/);
  const pictures = body.match(/<img [^>]*>/g) ?? [];
  assert.equal(pictures.length, 1);
  assert(pictures[0].includes(`src="${shown}"`) && pictures[0].includes('loading="lazy"'), pictures[0]);
  assert.doesNotMatch(body, /<link[^>]*rel="preload"[^>]*as="image"/, "nothing asks for the picture a second time");
  assert.equal(link(body, "Open full size"), shown);
  assert.equal(link(body, "Read the log"), `/jobs/${JOB_ID}/log/${LOG_ID}`);
  assert.equal(link(body, "Download"), `/jobs/${JOB_ID}/files/${TRACE_ID}`);
  assert.equal(testid(body, "result-note"), undefined, "a failed job has no row for a result");
  assert.equal(link(body, "Show the result"), undefined);
});

test("the files of a job that did not fail: a closed screenshot, or what there is to say", async () => {
  handler.data.jobDetail = jobDetail({ status: "SUCCEEDED" });
  handler.data.attempts = [attempt({ status: "SUCCEEDED" })];
  handler.data.artifacts = [artifact()];
  const { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.match(body, /<details class="shots"><summary>Screenshot at the end \(47\.1 KiB\)<\/summary>/);
  assert.match(visibleText(body), /Screenshot at the end of the run, attempt 1\./);
  handler.data.artifacts = [];
  assert.match(visibleText((await dashboard.get(`/jobs/${JOB_ID}`)).body), /No screenshot is stored\./);
  handler.data.jobDetail = jobDetail();
  assert.match(visibleText((await dashboard.get(`/jobs/${JOB_ID}`)).body), /Files arrive when a run ends\./);
  failing = "artifacts";
  assert.match(visibleText((await dashboard.get(`/jobs/${JOB_ID}`)).body), /The files could not be loaded\./);
});

test("a job that succeeded leads to its result, or says why not", async () => {
  const show = async (changes) => {
    handler.data.jobDetail = jobDetail({ status: "SUCCEEDED", ...changes });
    const { body } = await dashboard.get(`/jobs/${JOB_ID}`);
    return [testid(body, "result-note"), link(body, "Show the result"), /<h2>Result<\/h2>/.test(body)];
  };
  const path = `/jobs/${JOB_ID}/result`;
  const before = api.state.requests.length;
  assert.deepEqual(await show({ result_access: "job_readers" }), ["What the workflow returned.", path, true]);
  assert.deepEqual(await show({ result_access: "restricted" }), ["What the workflow returned. Its results are restricted.", path, true]);
  assert.deepEqual(await show({ result_access: "brand_new" }), ["What the workflow returned.", path, true]);
  const withheld = { result_access: "restricted", result_withheld: true, result: null };
  assert.deepEqual(await show(withheld), ["Restricted: your access does not include it.", undefined, true]);
  assert.deepEqual(await show({ result_access: undefined, result_withheld: undefined }), [undefined, undefined, false], "an older API");
  assert.deepEqual(await show({ status: "RUNNING", result: null, result_access: "job_readers" }), [undefined, undefined, false]);
  const asked = api.state.requests.slice(before).filter(({ path: address }) => address.endsWith("/result"));
  assert.equal(asked.length, 0, "the job page never asks for the result");
});

test("a file that is kept from you has no picture and no button", async () => {
  const files = (withheld) => [
    artifact({ download_withheld: withheld }),
    artifact({ id: LOG_ID, artifact_type: "log" }),
    artifact({ id: TRACE_ID, artifact_type: "trace", download_withheld: withheld }),
  ];
  const shot = `/jobs/${JOB_ID}/files/${artifact().id}`;
  const trace = `/jobs/${JOB_ID}/files/${TRACE_ID}`;
  for (const status of ["FAILED", "SUCCEEDED"]) {
    handler.data.jobDetail = jobDetail({ status, result_access: "job_readers" });
    handler.data.attempts = [attempt({ status })];
    handler.data.artifacts = files(false);
    let { body } = await dashboard.get(`/jobs/${JOB_ID}`);
    assert(body.includes(`src="${shot}"`) && body.includes(`href="${trace}"`), "both can be opened at first");

    // Marked while the page is open: the next refresh draws neither.
    handler.data.jobDetail = jobDetail({ status, result_access: "restricted", result_withheld: true, result: null });
    handler.data.artifacts = files(true);
    for (const rsc of [false, true]) {
      ({ body } = await dashboard.get(`/jobs/${JOB_ID}`, { rsc }));
      for (const path of [shot, trace]) assert.equal(body.includes(path), false, `${status} rsc=${rsc} ${path}`);
    }
    ({ body } = await dashboard.get(`/jobs/${JOB_ID}`));
    const why = testid(body, "no-picture") ?? "";
    assert.match(why, /restricted like the result, because it shows the same page\. It needs the right “result:read”/);
    assert.doesNotMatch(why, /trace:read/);
    assert.match(testid(body, "trace-refused") ?? "", /needs two rights, and at least one is missing: “trace:read”.*“result:read”/);
    assert.equal((artifactTable(body).match(/no access/g) ?? []).length, 2);
    assert.equal(link(body, "Read the log"), `/jobs/${JOB_ID}/log/${LOG_ID}`, "the log is never restricted");
  }
  handler.data.jobDetail = jobDetail({ status: "SUCCEEDED" });
  const { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.match(testid(body, "trace-refused") ?? "", /“trace:read”/);
  assert.doesNotMatch(testid(body, "trace-refused") ?? "", /result:read/, "only a restricted version asks for both");
});

test("why a file did not open is told only from fixed texts", async () => {
  const told = async (query) => testid((await dashboard.get(`/jobs/${JOB_ID}${query}`)).body, "file-problem");
  assert.match(await told("?file=no-right"), /trace:read/);
  assert.match(await told("?file=gone"), /expired/);
  assert.match(await told("?file=restricted"), /“result:read”/);
  assert.doesNotMatch(await told("?file=restricted"), /trace:read/);
  assert.doesNotMatch(await told("?file=no-right"), /result:read/);
  handler.data.jobDetail = jobDetail({ result_access: "restricted" });
  assert.match(await told("?file=no-right"), /needs two rights, and at least one is missing: “trace:read”.*“result:read”/);
  for (const query of ["", "?file=", "?file=toString", "?file=__proto__", "?file=Call%20555", "?file=gone&file=gone"]) {
    assert.equal(await told(query), undefined, query);
  }
});

test("artifacts: none says so, more than 200 are cut with a note", async () => {
  let { body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.match(body, /No artifacts\./);
  assert.equal(testid(body, "artifacts-truncated"), undefined);
  handler.data.artifacts = many(201, ({ id }) => artifact({ id }));
  ({ body } = await dashboard.get(`/jobs/${JOB_ID}`));
  assert.equal((artifactTable(body).match(/<tr/g) ?? []).length, 201, "a heading row and 200 artifacts");
  assert.match(testid(body, "artifacts-truncated") ?? "", /first 200 artifacts/);
});

test("when artifacts fail, only that section says so", async () => {
  failing = "artifacts";
  const { status, body } = await dashboard.get(`/jobs/${JOB_ID}`);
  assert.equal(status, 200);
  assert.deepEqual(testids(body, "problem-kind"), ["server"]);
  assert.match(body, /<h2[^>]*>Artifacts<\/h2>/);
  assert.match(body, /<caption>Attempts<\/caption>/);
  assert.match(body, /job\.status_changed/);
  assert.equal(testid(body, "job-status"), "Running");
});

const CHOSEN = `/jobs?job=${JOB_ID}`;
const askedSince = (from) => api.state.requests.slice(from).map(({ path }) => path);

test("the list shows the jobs that go on before the ones that ended, and says how many of each are on the page", async () => {
  handler.data.jobs = minutesApart(4, (index) => ({ status: ["RUNNING", "FAILED", "QUEUED", "SUCCEEDED"][index] }));
  const [running, failed, queued, done] = ids(handler.data.jobs);
  let { body } = await dashboard.get("/jobs");
  assert.deepEqual(listedIds(body), [queued, running, done, failed]);
  assert.deepEqual(testids(body, "group-count"), ["2 on this page", "2 on this page"]);
  assert.match(visibleText(body), /Not ended yet .* Ended /);
  ({ body } = await dashboard.get("/jobs?status=FAILED"));
  assert.doesNotMatch(visibleText(body), /Not ended yet/);
});

test("the states carry exact numbers only when the API counts them, and none for one workflow", async () => {
  handler.data.jobs = jobs(3, (index) => ({ status: index === 0 ? "FAILED" : "RUNNING" }));
  assert.deepEqual(testids((await dashboard.get("/jobs")).body, "state-count"), ["3", "0", "0", "2", "0", "0", "0", "1", "0", "0"]);
  assert.deepEqual(testids((await dashboard.get("/jobs?status=FAILED")).body, "state-count")[0], "3", "of all jobs, not of the list");
  const before = api.state.requests.length;
  assert.deepEqual(testids((await dashboard.get(`/jobs?workflow_id=${FAMILY}`)).body, "state-count"), []);
  assert(!askedSince(before).includes("/api/v1/jobs/stats"));
  handler.data.lacksStats = true;
  try {
    const { status, body } = await dashboard.get("/jobs");
    assert.equal(status, 200);
    assert.deepEqual(testids(body, "state-count"), []);
    assert.equal(testid(body, "problem-kind"), undefined);
  } finally {
    handler.data.lacksStats = false;
  }
});

test("while nobody has chosen a job, the newest failed one is shown from the list alone, without picture or button", async () => {
  handler.data.jobs = minutesApart(4, (index) =>
    index === 1 || index === 2 ? { status: "FAILED", last_error_code: index === 2 ? "WORKER_LOST" : "WORKFLOW_ERROR" } : {},
  );
  const newest = handler.data.jobs[2].id;
  handler.data.artifacts = [artifact()];
  const before = api.state.requests.length;
  const { body } = await dashboard.get("/jobs");
  assert.deepEqual(askedSince(before).sort(), ["/api/v1/jobs", "/api/v1/jobs/stats"], "nothing more is asked at each refresh");
  assert.equal(testid(body, "pane-told"), "Its worker stopped answering.");
  assert.equal(link(body, "Open report"), `/jobs/${newest}`);
  assert.equal(link(body, "Choose this job"), `/jobs?job=${newest}`);
  assert.match(testid(body, "suggested") ?? "", /newest on this page that failed/);
  assert.doesNotMatch(body, /<img|data-action=/, "another job can take its place at the next refresh");
  assert.equal((body.match(/aria-current="true"/g) ?? []).length, 1);
});

test("a chosen job is told as on its report, with its picture once and no link asked for", async () => {
  failedJob();
  handler.data.artifacts = [artifact({ attempt_id: ATTEMPT_2 })];
  handler.data.jobs = [job({ status: "FAILED" })];
  const before = api.state.requests.length;
  const { body } = await dashboard.get(CHOSEN);
  assert.equal(testid(body, "pane-status"), "Failed");
  assert.equal(testid(body, "pane-told"), "The run failed before the worker reported that the browser was ready.");
  const pictures = body.match(/<img [^>]*>/g) ?? [];
  assert.equal(pictures.length, 1);
  assert(pictures[0].includes('loading="lazy"') && pictures[0].includes(`/jobs/${JOB_ID}/files/`), pictures[0]);
  assert.doesNotMatch(body, /<link[^>]*rel="preload"[^>]*as="image"/);
  assert(!askedSince(before).some((path) => path.includes("download-url")));
  assert.equal(testid(body, "suggested"), undefined);
  for (const rsc of [false, true]) {
    const shown = (await dashboard.get(CHOSEN, { rsc })).body;
    for (const hidden of [SECRET_INPUT, SECRET_RESULT, "EXECUTION-HIDDEN", "REQUIREMENTS-HIDDEN"]) assert.equal(shown.includes(hidden), false, hidden);
  }
  handler.data.artifacts = [artifact({ download_withheld: true })];
  const kept = (await dashboard.get(CHOSEN)).body;
  assert.doesNotMatch(kept, /<img/);
  assert.match(testid(kept, "no-picture") ?? "", /restricted like the result/);
});

test("the chosen job, the state, the workflow and the page survive each other", async () => {
  handler.data.jobs = jobs(120, () => ({ status: "FAILED" }));
  const { body } = await dashboard.get(`/jobs?status=FAILED&workflow_id=${FAMILY}&offset=50&job=${JOB_ID.toUpperCase()}`);
  const family = `workflow_id=${FAMILY}`;
  assert.equal(filterLink(body, "Running"), `/jobs?status=RUNNING&${family}&job=${JOB_ID}`);
  assert.equal(link(body, "Clear"), `/jobs?status=FAILED&job=${JOB_ID}`);
  assert.equal(link(body, "Next"), `/jobs?status=FAILED&${family}&offset=100&job=${JOB_ID}`);
  assert.equal(link(body, "Previous"), `/jobs?status=FAILED&${family}&job=${JOB_ID}`);
  const other = listedIds(body)[0];
  assert(body.replaceAll("&amp;", "&").includes(`href="/jobs?status=FAILED&${family}&offset=50&job=${other}"`), "a row changes only the job");
});

test("a chosen job that is not here, cannot be read or is no id leaves the list alone", async () => {
  let { status, body } = await dashboard.get(`/jobs?job=${MISSING_ID}`);
  assert.equal(status, 200);
  assert.match(testid(body, "job-gone") ?? "", /deleted/);
  assert.equal(link(body, "Choose no job"), "/jobs");
  assert.deepEqual(listedIds(body), [JOB_ID]);

  failing = "job";
  ({ status, body } = await dashboard.get(CHOSEN));
  assert.equal(status, 200);
  assert.deepEqual(testids(body, "problem-kind"), ["server"]);
  assert.deepEqual(listedIds(body), [JOB_ID]);
  failing = null;

  for (const query of ["job=%3Cb%3EWEIRD%3C%2Fb%3E", "job=..%2Fworkers", `job=${JOB_ID}&job=${JOB_ID}`]) {
    const before = api.state.requests.length;
    ({ body } = await dashboard.get(`/jobs?${query}`));
    assert.match(testid(body, "job-ignored") ?? "", /not recognised/, query);
    assert.equal(visibleText(body).includes("WEIRD"), false);
    assert.deepEqual(askedSince(before).sort(), ["/api/v1/jobs", "/api/v1/jobs/stats"], query);
  }
});

test("a headline that leaves the reason open has the recorded words beside it", async () => {
  const quotes = async (change) => {
    handler.data.jobDetail = jobDetail({ status: "FAILED" });
    handler.data.attempts = [attempt({ status: "FAILED", ...change })];
    return testids((await dashboard.get(`/jobs/${JOB_ID}`)).body, "reported-code");
  };
  assert.deepEqual(await quotes({ error_code: "BRAND_NEW", error_message: "words" }), ["BRAND_NEW", "BRAND_NEW"], "also in the details");
  assert.deepEqual(await quotes({ error_code: "WORKER_LOST", error_message: "words" }), ["WORKER_LOST"], "only in the details");
});

test("the new views also sent only authenticated GET requests", () => {
  assert.deepEqual(api.state.violations, []);
});
