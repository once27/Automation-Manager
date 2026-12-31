import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { readFileSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";
import { API_KEY, JOB_ID, MISSING_ID, POOL_ID, SESSION_ID, WORKER_ID, WORKFLOW_ID, defaultHandler, jobDetail, startFakeApi } from "./support/fake-api.mjs";
import { appDirectory, startDashboard } from "./support/dashboard.mjs";
import { ask, assertBuiltFilesChecked, assertHostCheck } from "./support/hosts.mjs";
import { h1Count, testid, titleOf } from "./support/html.mjs";
import { openBrowser, startLoginApi } from "./support/login-api.mjs";

// A separate directory, so this test never touches (or is touched by) `next dev`'s .next.
const DIST_DIR = ".next-build-check";
// `next build` with a custom distDir adds that directory's type paths to the tsconfig it reads. It reads this
// throwaway file (which extends the real one) so the checked-in tsconfig.json is never rewritten, even if the
// test run is killed. It is git-ignored.
const BUILD_TSCONFIG = "tsconfig.build-check.json";
const ROUTES = ["/", "/jobs", "/jobs/[id]", "/jobs/[id]/files/[artifact]", "/jobs/[id]/log/[artifact]", "/jobs/[id]/result", "/workers", "/workers/[id]", "/pools", "/pools/new", "/pools/[id]", "/workflows", "/workflows/[id]", "/settings", "/settings/keys", "/sessions", "/sessions/[id]", "/login", "/auth/start", "/auth/callback", "/auth/logout", "/actions/workers/[id]", "/actions/jobs/[id]", "/actions/pools", "/actions/pools/[id]", "/actions/pools/[id]/workers", "/actions/keys", "/actions/keys/[id]", "/actions/sessions/[id]", "/actions/aside"];

function files(directory) {
  const found = [];
  for (const entry of readdirSync(directory)) {
    const path = join(directory, entry);
    if (statSync(path).isDirectory()) found.push(...files(path));
    else found.push(path);
  }
  return found;
}

async function build(env) {
  const childEnv = { ...process.env };
  for (const name of Object.keys(childEnv)) {
    if (name.startsWith("BROWSERFLEET_DASHBOARD_")) delete childEnv[name];
  }
  // CI=true and NO_COLOR make the build behave as it does in CI; nothing below depends on its console output.
  Object.assign(childEnv, env, {
    DASHBOARD_DIST_DIR: DIST_DIR,
    DASHBOARD_TSCONFIG: BUILD_TSCONFIG,
    CI: "true",
    NO_COLOR: "1",
  });
  const nextCli = join(appDirectory, "node_modules/next/dist/bin/next");
  const child = spawn(process.execPath, [nextCli, "build"], { cwd: appDirectory, env: childEnv });
  let output = "";
  child.stdout.on("data", (chunk) => (output += chunk));
  child.stderr.on("data", (chunk) => (output += chunk));
  const [code] = await once(child, "exit");
  assert.equal(code, 0, output);
  return output;
}

/** Every class on a page has a rule. Tailwind says nothing about a class it cannot build, such as a colour that is not one of the tokens. */
function assertClassesBuilt(body, css, page) {
  const markup = body.replace(/<script[\s\S]*?<\/script>/g, "");
  for (const [, list] of markup.matchAll(/ class="([^"]+)"/g)) {
    for (const name of list.replaceAll("&#x27;", "'").split(/\s+/).filter(Boolean)) {
      const selector = `.${name.replace(/[^a-zA-Z0-9_-]/g, "\\$&")}`;
      assert(css.includes(selector), `${page}: the class ${name} has no rule in the built CSS`);
    }
  }
}

/** The same build with login: the settings are read at the start, and no session reaches a page, a file or a log. */
async function assertLoginInProduction(css) {
  const api = await startLoginApi();
  const origin = "https://fleet.example";
  const server = await startDashboard(
    {
      BROWSERFLEET_DASHBOARD_AUTH: "oidc",
      BROWSERFLEET_DASHBOARD_API_URL: api.url,
      BROWSERFLEET_DASHBOARD_URL: origin,
      DASHBOARD_DIST_DIR: DIST_DIR,
    },
    { command: "start" },
  );
  try {
    await server.get("/login"); // waits until it listens
    const browser = openBrowser(ask, server.base, origin);
    assert.equal((await browser.get("/jobs")).location, `${origin}/login?next=%2Fjobs`);
    assertClassesBuilt((await browser.get("/login?problem=busy&notice=logged_out")).body, css, "/login");
    assert.equal((await browser.logIn("ada", { next: "/jobs" })).location, `${origin}/jobs`);
    const token = browser.jar.get("__Host-bf_session").value;
    for (const page of ["/", "/jobs", `/jobs/${JOB_ID}`, "/workers", "/settings", "/login"]) {
      for (const headers of [{}, { RSC: "1" }]) {
        const { status, body } = await browser.get(page, { headers });
        assert.equal(status, 200, page);
        assert.equal(body.includes(token), false, `${page} contains the session`);
        if (!headers.RSC) assertClassesBuilt(body, css, page);
      }
    }
    assert.equal(testid((await browser.get("/jobs")).body, "account-name"), "ada@acme.example");
    // The forms, which only an administrator gets.
    const admin = openBrowser(ask, server.base, origin);
    await admin.logIn("cleo");
    for (const page of ["/pools", "/pools/new", `/pools/${POOL_ID}`, "/settings/keys", "/sessions", `/sessions/${SESSION_ID}`]) {
      const { status, body } = await admin.get(page);
      assert.equal(status, 200, page);
      assertClassesBuilt(body, css, page);
    }
    assert.equal((await admin.post("/auth/logout")).status, 303);
    assert.equal((await browser.post("/auth/logout", { from: "https://evil.example" })).status, 403);
    assert.equal((await browser.post("/auth/logout")).location, `${origin}/login?notice=logged_out`);
    assert.equal(api.state.sessions.size, 0);
    assert.deepEqual(api.state.violations, []);
    for (const file of files(join(appDirectory, DIST_DIR))) {
      assert.equal(readFileSync(file).includes(token), false, `${file} contains the session`);
    }
    const secrets = [token, ...api.state.starts.flatMap((start) => Object.values(start)), "code=ada"];
    for (const secret of secrets) assert.equal(server.output().includes(secret), false, "a secret of the login is logged");
  } finally {
    await server.stop();
    await api.close();
  }
}

test("a production build makes no API calls, bundles no key and renders every route per request", { timeout: 400_000 }, async () => {
  const api = await startFakeApi(defaultHandler);
  const buildTsconfigPath = join(appDirectory, BUILD_TSCONFIG);
  writeFileSync(buildTsconfigPath, '{ "extends": "./tsconfig.json" }\n');
  const realTsconfig = readFileSync(join(appDirectory, "tsconfig.json"));
  rmSync(join(appDirectory, DIST_DIR), { recursive: true, force: true });
  try {
    await build({
      BROWSERFLEET_DASHBOARD_API_URL: api.url,
      BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
    });

    assert.equal(api.state.requests.length, 0, "the build must not call the API");
    assert(
      readFileSync(join(appDirectory, "tsconfig.json")).equals(realTsconfig),
      "the build must not rewrite the checked-in tsconfig.json",
    );

    const built = files(join(appDirectory, DIST_DIR));
    assert(built.length > 0);
    for (const file of built) {
      const bytes = readFileSync(file);
      assert.equal(bytes.includes(API_KEY), false, `${file} contains the API key`);
    }
    for (const file of files(join(appDirectory, DIST_DIR, "static"))) {
      assert.equal(
        readFileSync(file).includes("BROWSERFLEET_DASHBOARD_"),
        false,
        `${file} names a dashboard environment variable`,
      );
    }

    // The built stylesheet loads nothing but its own font, from the dashboard itself. Comments are removed first: Tailwind's licence has a URL.
    const sheets = files(join(appDirectory, DIST_DIR, "static")).filter((file) => file.endsWith(".css"));
    assert(sheets.length > 0, "a stylesheet is built");
    const css = sheets.map((file) => readFileSync(file, "utf8")).join("\n").replace(/\/\*[\s\S]*?\*\//g, "");
    assert.doesNotMatch(css, /url\(\s*["']?(https?:)?\/\/|@import/i);
    const loaded = [...css.matchAll(/url\(\s*["']?([^"')]*)["']?\s*\)/gi)].map(([, address]) => address);
    assert(loaded.length > 0, "the bundled font is found");
    for (const address of loaded) assert.match(address, /^(?:\.\.|\/_next\/static)\/media\/mona-sans-[\w.-]+\.woff2$/);
    for (const [face] of css.matchAll(/@font-face\s*\{[^}]*\}/gi)) assert.match(face, /font-family:\s*["']?Mona Sans Variable/i);

    // Dynamic routes are read from the build manifests, not from the console table, whose glyphs and layout
    // vary with the terminal, locale and CI. A route that is prerendered appears in prerender-manifest.json;
    // /_not-found is static, which shows the manifest does distinguish the two.
    const manifest = (name) => JSON.parse(readFileSync(join(appDirectory, DIST_DIR, name), "utf8"));
    const builtRoutes = Object.values(manifest("app-path-routes-manifest.json"));
    const prerendered = Object.keys(manifest("prerender-manifest.json").routes);
    assert(prerendered.includes("/_not-found"), "the manifest lists static routes");
    for (const route of ROUTES) {
      assert(builtRoutes.includes(route), `${route} is built`);
      assert.equal(prerendered.includes(route), false, `${route} must be rendered per request, not prerendered`);
    }
    assert.equal(api.state.requests.length, 0);

    // The same build, served by `next start`: no key in any page, and the error paths still hold.
    const server = await startDashboard(
      {
        BROWSERFLEET_DASHBOARD_API_URL: api.url,
        BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
        BROWSERFLEET_DASHBOARD_URL: "https://fleet.example",
        DASHBOARD_DIST_DIR: DIST_DIR,
      },
      { command: "start" },
    );
    try {
      // A result that is shown, so that the classes of its page are checked too.
      defaultHandler.data.jobDetail = jobDetail({ status: "SUCCEEDED", result_access: "restricted", result: { count: 2 ** 60, rows: [1] } });
      const pages = ["/", "/jobs", "/workers", `/jobs/${JOB_ID}`, `/jobs/${JOB_ID}/result`, `/workers/${WORKER_ID}`, "/pools", `/pools/${POOL_ID}`, "/workflows", `/workflows/${WORKFLOW_ID}`, "/settings", "/settings/keys", "/sessions", `/sessions/${SESSION_ID}`];
      const views = ["/jobs?workflow_id=33333333-3333-4333-8333-333333333333", `/jobs/${JOB_ID}?events=200`];
      for (const page of [...pages, ...views, "/no-such-page"]) {
        const { body } = await server.get(page);
        assert.doesNotMatch(body, /<(link|script|img)[^>]*(href|src)="(https?:)?\/\//, `${page} loads from another host`);
        assertClassesBuilt(body, css, page);
      }
      for (const page of pages) {
        for (const rsc of [false, true]) {
          const { status, body } = await server.get(page, { rsc });
          assert.equal(status, 200, page);
          assert.equal(body.includes(API_KEY), false, `${page} rsc=${rsc} contains the key`);
        }
      }
      // A notFound() thrown by a page is answered with status 404 and an error shell that the browser fills in
      // (Next 16.4 behaviour, also for a bare notFound() call), so only its status can be checked without a
      // browser. A URL that matches no route is rendered on the server with the layout.
      for (const page of [`/jobs/${MISSING_ID}`, `/workers/${MISSING_ID}`, `/workflows/${MISSING_ID}`, "/jobs/not-a-uuid"]) {
        assert.equal((await server.get(page)).status, 404, page);
      }
      const unmatched = await server.get("/no-such-page");
      assert.equal(unmatched.status, 404);
      assert.equal(h1Count(unmatched.body), 1);
      assert.equal(titleOf(unmatched.body), "Not found | BrowserFleet");
      assert.match(unmatched.body, /<nav[^>]*aria-label="Main"/);
      // The build did not know BROWSERFLEET_DASHBOARD_URL, so this also shows that it is read at the start.
      await assertHostCheck(server, api, { publicName: "fleet.example", jobPath: `/jobs/${JOB_ID}` });
      await assertBuiltFilesChecked(server);
      assert(api.state.requests.length > 0, "pages call the API at request time");
      assert.deepEqual(api.state.violations, []);
    } finally {
      await server.stop();
    }

    await assertLoginInProduction(css);

    const password = "PASSWORD-SENTINEL-9f3";
    const credentialed = await startDashboard(
      {
        BROWSERFLEET_DASHBOARD_API_URL: api.url.replace("http://", `http://dashuser:${password}@`),
        BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
        DASHBOARD_DIST_DIR: DIST_DIR,
      },
      { command: "start" },
    );
    try {
      for (const rsc of [false, true]) {
        const { body } = await credentialed.get("/workers", { rsc });
        assert.equal(body.includes(password), false);
        if (!rsc) assert.equal(testid(body, "problem-kind"), "config");
      }
    } finally {
      await credentialed.stop();
    }
  } finally {
    await api.close();
    rmSync(join(appDirectory, DIST_DIR), { recursive: true, force: true });
    rmSync(buildTsconfigPath, { force: true });
  }
});
