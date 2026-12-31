// The Settings page: what the operator has set for the tenant, read-only.
import assert from "node:assert/strict";
import test from "node:test";
import { startDashboard } from "./support/dashboard.mjs";
import { API_KEY, envelope, makeHandler, startFakeApi, tenantSettings } from "./support/fake-api.mjs";
import { ask, askWhenUp } from "./support/hosts.mjs";
import { h1Count, testid, titleOf, visibleText } from "./support/html.mjs";
import { openBrowser, startLoginApi } from "./support/login-api.mjs";

const PATH = "/api/v1/tenant/settings";
const handler = makeHandler();
let api;
let dashboard;

test.before(async () => {
  api = await startFakeApi(handler);
  dashboard = await startDashboard({ BROWSERFLEET_DASHBOARD_API_URL: api.url, BROWSERFLEET_DASHBOARD_API_KEY: API_KEY });
});
test.after(async () => {
  await dashboard?.stop();
  await api?.close();
});
test.beforeEach(() => {
  handler.data.settings = tenantSettings();
});

const markupOf = (body) => body.replace(/<script[\s\S]*?<\/script>/g, "");
/** The page without the header, which has buttons of its own. */
const mainOf = (body) => /<main[\s\S]*<\/main>/.exec(markupOf(body))[0];

test("the page shows the settings, says who changes them, and offers no change", { timeout: 90_000 }, async () => {
  await dashboard.get("/settings");
  const from = api.state.requests.length;
  const { status, body } = await dashboard.get("/settings");
  assert.equal(status, 200);
  assert.deepEqual(api.state.requests.slice(from).map(({ path, search }) => path + search), [PATH]);
  assert.equal(h1Count(body), 1);
  assert.equal(titleOf(body), "Settings | BrowserFleet");
  assert.match(markupOf(body), /<a[^>]*aria-current="page"[^>]*>Settings<\/a>/);
  assert.match(testid(body, "settings-who"), /Only the operator can change it, with the command line\./);
  assert.equal(testid(body, "setting-jobs"), "10 jobs");
  assert.equal(testid(body, "setting-files"), "30 days");
  assert.equal(testid(body, "setting-files-why"), "This period was set for this tenant.");
  assert.equal(testid(body, "setting-traces"), "Not allowed");
  for (const command of ["set-tenant-limit", "set-artifact-retention", "set-artifact-capture"]) {
    assert(body.includes(`<code>${command}</code>`), command);
  }
  assert.equal(testid(body, "problem-kind"), undefined);
  assert.doesNotMatch(body, /data-testid="settings-you"/, "nobody is logged in");
  assert.doesNotMatch(mainOf(body), /<(?:form|button|input|a)[\s>]/, "nothing to press, and no link that leads nowhere");
});

test("forever says whether it was set for the tenant or is the default, and the other values have their words", async () => {
  handler.data.settings = tenantSettings({
    max_concurrent_jobs: null,
    artifact_retention: { days: null, source: "default" },
    traces: { allowed: true, max_days: 7 },
  });
  let { body } = await dashboard.get("/settings");
  assert.equal(testid(body, "setting-jobs"), "No limit");
  assert.equal(testid(body, "setting-files"), "Forever");
  assert.equal(testid(body, "setting-files-why"), "No period was set for this tenant, and this installation has no default.");
  assert.equal(testid(body, "setting-traces"), "Allowed, kept for 7 days");
  assert.doesNotMatch(visibleText(body), /\bnull\b/);

  handler.data.settings = tenantSettings({ artifact_retention: { days: null, source: "forever" } });
  ({ body } = await dashboard.get("/settings"));
  assert.equal(testid(body, "setting-files"), "Forever");
  assert.equal(testid(body, "setting-files-why"), "“Keep forever” was set for this tenant.");

  handler.data.settings = tenantSettings({ artifact_retention: { days: 14, source: "default" } });
  ({ body } = await dashboard.get("/settings"));
  assert.equal(testid(body, "setting-files"), "14 days");
  assert.match(testid(body, "setting-files-why"), /^This is the default of this installation\./);
});

test("how long jobs are kept has no value, and nothing asks for the API keys", async () => {
  const { body } = await dashboard.get("/settings");
  assert.match(testid(body, "setting-history"), /^This is set for the whole installation, not for each tenant\. The dashboard cannot read the value/);
  assert.equal(testid(body, "setting-keys"), "API keys are shown here only to administrators who log in, and this dashboard has no login.");
  assert.equal(api.state.requests.some(({ path }) => path.includes("api-keys")), false, "the key is not used to ask for keys");
});

test("an older API and an API that fails are told apart", async () => {
  handler.data.settings = null;
  let { status, body } = await dashboard.get("/settings");
  assert.equal(status, 200);
  assert.match(testid(body, "settings-too-old"), /^This BrowserFleet API is too old/);
  assert.equal(testid(body, "problem-kind"), undefined);
  assert.equal(testid(body, "setting-jobs"), undefined);
  for (const [answer, kind] of [
    [envelope(500, "INTERNAL_ERROR"), "server"],
    [envelope(403, "INSUFFICIENT_SCOPE"), "forbidden"],
    [envelope(401, "INVALID_API_KEY"), "unauthorized"],
    [tenantSettings({ max_concurrent_jobs: undefined }), "invalid"],
  ]) {
    handler.data.settings = answer;
    ({ status, body } = await dashboard.get("/settings"));
    assert.equal(status, 200, kind);
    assert.equal(testid(body, "problem-kind"), kind);
    assert.equal(testid(body, "settings-too-old"), undefined, kind);
    assert.equal(testid(body, "setting-jobs"), undefined, kind);
    assert.equal(h1Count(body), 1, kind);
  }
});

test("only authenticated GET requests were sent", () => {
  assert(api.state.requests.length > 0);
  assert.deepEqual(api.state.violations, []);
});

test("with login each person sees the settings of the own tenant, and nothing about the shared key", { timeout: 180_000 }, async () => {
  await dashboard.stop(); // Next runs one development server in a folder; this is the file's last test
  const loginApi = await startLoginApi();
  const { acme, globex } = loginApi.state.tenants;
  acme.handler.data.settings = tenantSettings({ max_concurrent_jobs: 3 });
  globex.handler.data.settings = tenantSettings({ max_concurrent_jobs: 44 });
  const server = await startDashboard((base) => ({
    BROWSERFLEET_DASHBOARD_AUTH: "oidc",
    BROWSERFLEET_DASHBOARD_URL: base,
    BROWSERFLEET_DASHBOARD_API_URL: loginApi.url,
  }));
  try {
    await askWhenUp(server, "/login", {});
    // An operator and a viewer.
    for (const [person, limit] of [["ada", "3 jobs"], ["bob", "44 jobs"]]) {
      const browser = openBrowser(ask, server.base, server.base);
      await browser.logIn(person, { next: "/settings" });
      const { status, body } = await browser.get("/settings");
      assert.equal(status, 200, person);
      assert.equal(testid(body, "setting-jobs"), limit, person);
      assert.match(testid(body, "setting-history"), /whole installation/);
      const role = person === "ada" ? "operator" : "viewer";
      assert.match(visibleText(body), new RegExp(`with the role\\s+${role}\\s*\\. With it you can:`), "each person sees the own role");
      assert.equal(/submit, cancel and retry jobs/.test(visibleText(body)), role === "operator", "and what it may do, as the API says it");
    }
    const browser = openBrowser(ask, server.base, server.base);
    await browser.logIn("ada", { next: "/settings" });
    loginApi.state.sessions.clear();
    const { body } = await browser.get("/settings");
    assert.match(body, /Your session has ended/);
    assert(body.includes('href="/login?next=%2Fsettings"'), "the way back in leads here");
    assert.deepEqual(loginApi.state.violations, []);
  } finally {
    await server.stop();
    await loginApi.close();
  }
});
