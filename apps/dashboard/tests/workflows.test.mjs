import assert from "node:assert/strict";
import test from "node:test";
import {
  API_KEY,
  MISSING_ID,
  WORKFLOW_ID,
  envelope,
  makeHandler,
  many,
  startFakeApi,
  workflow,
  workflowVersion,
} from "./support/fake-api.mjs";
import { startDashboard } from "./support/dashboard.mjs";
import { h1Count, testid, testids, titleOf, visibleText } from "./support/html.mjs";

const handler = makeHandler();
const DETAIL = `/workflows/${WORKFLOW_ID}`;
let failure = null; // the response every workflow request gets instead of data
let detailFails = false; // only the requests for one workflow fail
let api;
let dashboard;

test.before(async () => {
  api = await startFakeApi((url, request) => {
    if (failure && url.pathname.startsWith("/api/v1/workflows")) return failure;
    if (detailFails && url.pathname.startsWith("/api/v1/workflows/")) return envelope(500, "INTERNAL_ERROR");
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
  failure = null;
  detailFails = false;
  handler.data.workflows = [workflow()];
  handler.data.versions = [workflowVersion()];
});

const workflows = (count) => many(count, ({ id, index }) => workflow({ id, name: `flow-${index}` }));
const link = (html, text) => new RegExp(`<a[^>]*href="([^"]*)"[^>]*>${text}</a>`).exec(html)?.[1]?.replaceAll("&amp;", "&");

test("the workflows list shows name, state, created time, its newest version and a link to the jobs", { timeout: 90_000 }, async () => {
  const before = api.state.requests.length;
  const { status, body } = await dashboard.get("/workflows");
  assert.equal(status, 200);
  assert.equal(link(body, "example\\.page_title"), DETAIL);
  assert.equal(testid(body, "workflow-enabled"), "Enabled");
  assert.match(body, /2026-12-15 09:00:00 UTC/);
  assert.equal(link(body, "View jobs"), `/jobs?workflow_id=${WORKFLOW_ID}`);
  assert.match(body, /aria-label="View jobs of example\.page_title"/, "the links of two rows can be told apart");
  assert.deepEqual(
    api.state.requests.slice(before).map((request) => request.path + request.search),
    ["/api/v1/workflows?limit=51&offset=0", `/api/v1/workflows/${WORKFLOW_ID}`],
    "one extra row detects a real next page, and a short list asks once for the versions of each",
  );
  assert.equal(h1Count(body), 1);
  assert.match(body, /<h1[^>]*>Workflows<\/h1>/);
  assert.equal(titleOf(body), "Workflows | BrowserFleet");
  assert.equal(testid(body, "flow-version"), "1.0.0");
  assert.equal(testid(body, "flow-repeat"), "Not safe to repeat: the job ends, and a person decides.");
  assert.match(body, /<a(?=[^>]*aria-current="page")[^>]*>Workflows<\/a>/);
  assert.doesNotMatch(visibleText(body), /(oldest|newest) first/i, "the API orders by id");
});

test("the versions are asked for only while the whole list is short, and one that cannot be read is said", async () => {
  const asked = async (count) => {
    handler.data.workflows = workflows(count);
    const before = api.state.requests.length;
    const { body } = await dashboard.get("/workflows");
    return { body, calls: api.state.requests.length - before };
  };
  assert.equal((await asked(12)).calls, 13);
  const { body, calls } = await asked(13);
  assert.equal(calls, 1);
  assert.equal(testid(body, "flow-version"), undefined);
  assert.match(visibleText(body), /Open a workflow to see its versions/);

  handler.data.workflows = [workflow()];
  detailFails = true;
  const unread = (await dashboard.get("/workflows")).body;
  assert.match(visibleText(unread), /Its versions could not be read/);
  assert.equal(testid(unread, "workflow-enabled"), "Enabled", "the rest of the row stays");
});

test("paging: exactly 50 rows has no next page, 51 rows has one and shows 50", async () => {
  handler.data.workflows = workflows(50);
  let { body } = await dashboard.get("/workflows");
  assert.equal(testids(body, "workflow-enabled").length, 50);
  assert.equal(link(body, "Next"), undefined, "no empty last page");
  assert.equal(link(body, "Previous"), undefined);

  handler.data.workflows = workflows(51);
  ({ body } = await dashboard.get("/workflows"));
  assert.equal(testids(body, "workflow-enabled").length, 50);
  assert.equal(link(body, "Next"), "/workflows?offset=50");
  assert.equal(link(body, "Previous"), undefined);

  ({ body } = await dashboard.get("/workflows?offset=50"));
  assert.equal(api.state.requests.at(-1).search, "?limit=51&offset=50");
  assert.equal(testids(body, "workflow-enabled").length, 1);
  assert.equal(link(body, "flow-50"), "/workflows/00000000-0000-4000-8000-000000000050");
  assert.equal(link(body, "Next"), undefined);
  assert.equal(link(body, "Previous"), "/workflows");
});

test("an offset past the end does not claim there are no workflows, and junk is the first page", async () => {
  const { body } = await dashboard.get("/workflows?offset=120");
  assert.match(body, /No workflows on this page/);
  assert.doesNotMatch(body, /No workflows are registered/);
  assert.equal(link(body, "Previous"), "/workflows?offset=70");
  for (const junk of ["-3", "1e3", "x", "1&offset=2"]) {
    await dashboard.get(`/workflows?offset=${junk}`);
    assert.equal(api.state.requests.findLast(({ path }) => path === "/api/v1/workflows").search, "?limit=51&offset=0", junk);
  }
});

test("an empty list says so", async () => {
  handler.data.workflows = [];
  const { status, body } = await dashboard.get("/workflows");
  assert.equal(status, 200);
  assert.match(body, /No workflows are registered/);
  assert.match(testid(body, "no-workflows") ?? "", /“workflow:write”.*POST \/api\/v1\/workflows/);
});

test("disabled is said in words, and an unknown state is a placeholder, not disabled", async () => {
  handler.data.workflows = [
    workflow(),
    workflow({ id: MISSING_ID, enabled: false }),
    ...[null, "false", 0].map((enabled, index) => workflow({ id: `odd-${index}`, enabled })),
  ];
  const { body } = await dashboard.get("/workflows");
  assert.deepEqual(testids(body, "workflow-enabled"), ["Enabled", "Disabled", "—", "—", "—"]);
});

test("null and odd fields render as the id and placeholders", async () => {
  handler.data.workflows = [
    workflow({ name: null, created_at: null }),
    workflow({ id: "n1", name: "  ", created_at: { x: 1 } }),
  ];
  const { status, body } = await dashboard.get("/workflows");
  assert.equal(status, 200);
  assert.equal(link(body, WORKFLOW_ID), DETAIL);
  assert.equal(link(body, "n1"), "/workflows/n1");
  // The jobs page ignores a filter that is not a UUID and would show every job.
  assert.doesNotMatch(body, /workflow_id=n1/);
  const text = visibleText(body);
  assert.doesNotMatch(text, /\bnull\b/);
  assert.doesNotMatch(text, /\[object Object\]/);
});

test("the detail shows the family and its versions, with one request", { timeout: 90_000 }, async () => {
  handler.data.versions = [
    workflowVersion(),
    workflowVersion({ id: "v2", version: "2.0.0", enabled: false, retry_safe: true, created_at: "2026-12-16T08:30:00Z" }),
  ];
  const before = api.state.requests.length;
  const { status, body } = await dashboard.get(DETAIL);
  assert.equal(status, 200);
  assert.deepEqual(
    api.state.requests.slice(before).map((request) => request.path),
    [`/api/v1/workflows/${WORKFLOW_ID}`],
    "the title and the page share one request",
  );
  assert.equal(titleOf(body), `Workflow ${WORKFLOW_ID} | BrowserFleet`);
  assert.equal(h1Count(body), 1);
  assert.match(body, /<h1[^>]*>example\.page_title<\/h1>/);
  assert.equal(testid(body, "workflow-enabled"), "Enabled");
  assert.equal(testid(body, "workflow-id"), WORKFLOW_ID);
  assert.match(body, /2026-12-15 09:00:00 UTC/);
  assert.equal(link(body, "View jobs"), `/jobs?workflow_id=${WORKFLOW_ID}`);
  assert.match(body, /<caption>Versions<\/caption>/);
  assert.deepEqual(testids(body, "version-name"), ["1.0.0", "2.0.0"]);
  assert.deepEqual(testids(body, "version-enabled"), ["Enabled", "Disabled"]);
  assert.deepEqual(testids(body, "version-retry-safe"), ["No", "Yes"]);
  assert.match(body, /2026-12-16 08:30:00 UTC/);
  assert.equal(testid(body, "workflow-disabled-note"), undefined);
  assert.equal(testid(body, "workflow-answer"), "New jobs can use it");
});

test("each version says who may see its results", async () => {
  const answers = [null, "job_readers", "restricted", "brand_new", undefined];
  handler.data.versions = answers.map((result_access, index) => workflowVersion({ id: `v${index}`, result_access }));
  const { body } = await dashboard.get(DETAIL);
  assert.match(body, /<th scope="col">Who sees results<\/th>/);
  assert.deepEqual(testids(body, "version-result-access"), ["Not said yet", "Everybody who sees jobs", "Restricted", "—", "—"]);
  assert.equal(body.includes("brand_new"), false);
});

test("a disabled family says that no version can be submitted, even one that reads enabled", async () => {
  handler.data.workflows = [workflow({ enabled: false })];
  const { body } = await dashboard.get(DETAIL);
  assert.equal(testid(body, "workflow-enabled"), "Disabled");
  assert.equal(testid(body, "version-enabled"), "Enabled");
  assert.match(testid(body, "workflow-disabled-note") ?? "", /no new job can be submitted for any of its versions/i);
});

test("unknown flags and null fields on the detail are placeholders, never disabled or no", async () => {
  handler.data.workflows = [workflow({ name: " ", enabled: null, created_at: null })];
  handler.data.versions = [
    workflowVersion({ version: null, enabled: null, retry_safe: null, created_at: null }),
    workflowVersion({ id: "v2", enabled: "false", retry_safe: 0 }),
  ];
  const { status, body } = await dashboard.get(DETAIL);
  assert.equal(status, 200);
  assert.match(body, new RegExp(`<h1[^>]*>${WORKFLOW_ID}</h1>`), "a blank name falls back to the id");
  assert.equal(testid(body, "workflow-enabled"), "—");
  assert.equal(testid(body, "workflow-disabled-note"), undefined);
  assert.deepEqual(testids(body, "version-name"), ["—", "1.0.0"]);
  assert.deepEqual(testids(body, "version-enabled"), ["—", "—"]);
  assert.deepEqual(testids(body, "version-retry-safe"), ["—", "—"]);
  const text = visibleText(body);
  assert.doesNotMatch(text, /\bnull\b/);
  assert.doesNotMatch(text, /Disabled/);
});

test("a workflow without versions says so", async () => {
  handler.data.versions = [];
  const { status, body } = await dashboard.get(DETAIL);
  assert.equal(status, 200);
  assert.match(body, /This workflow has no versions/);
});

test("a missing workflow and a malformed id give a not-found page, the malformed one without calling the API", async () => {
  const missing = await dashboard.get(`/workflows/${MISSING_ID}`);
  assert.equal(missing.status, 404);
  assert.equal(api.state.requests.at(-1).path, `/api/v1/workflows/${MISSING_ID}`);
  const { body } = await dashboard.get(`/workflows/${MISSING_ID}`, { rsc: true });
  assert.match(body, /Not found \| BrowserFleet/);
  assert.doesNotMatch(body, new RegExp(`Workflow ${MISSING_ID} \\| BrowserFleet`));

  const before = api.state.requests.length;
  const malformed = await dashboard.get("/workflows/not-a-uuid%2F..%2Fjobs");
  assert.equal(malformed.status, 404);
  assert.equal(api.state.requests.length, before);
});

test("workflow pages keep a heading, a title and the navigation when the API fails", async () => {
  failure = envelope(500, "INTERNAL_ERROR", "req-500");
  for (const [page, title] of [["/workflows", "Workflows"], [DETAIL, `Workflow ${WORKFLOW_ID}`]]) {
    const { status, body } = await dashboard.get(page);
    assert.equal(status, 200, page);
    assert.equal(testid(body, "problem-kind"), "server", page);
    assert.equal(h1Count(body), 1, page);
    assert.equal(titleOf(body), `${title} | BrowserFleet`);
    assert.match(body, /<nav[^>]*aria-label="Main"/, page);
    assert.doesNotMatch(body, /No workflows/, "a failure is not an empty list");
  }
});

test("a key without workflow:read is told which scope is missing", async () => {
  failure = envelope(403, "INSUFFICIENT_SCOPE");
  for (const page of ["/workflows", DETAIL]) {
    const { status, body } = await dashboard.get(page);
    assert.equal(status, 200, page);
    assert.equal(testid(body, "problem-kind"), "forbidden", page);
    assert.match(visibleText(body), /needs the workflow:read scope/, page);
  }
});

test("the package reference, entrypoint, checksum and config schema reach neither the HTML nor the RSC payload", async () => {
  for (const page of ["/workflows", DETAIL]) {
    for (const rsc of [false, true]) {
      const { status, body } = await dashboard.get(page, { rsc });
      assert.equal(status, 200, page);
      assert.match(body, page === DETAIL ? /1\.0\.0/ : /example\.page_title/, "the data was rendered");
      assert.doesNotMatch(body, /-HIDDEN|package_ref|entrypoint|checksum|config_schema/, `${page} rsc=${rsc}`);
    }
  }
});

test("only authenticated GET requests were sent", () => {
  assert(api.state.requests.length > 0, "the assertion below would be vacuous without requests");
  assert.deepEqual(api.state.violations, []);
});
