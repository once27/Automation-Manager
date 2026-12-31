// Login as the browser sees it: the pages and routes against an API that follows login-contract.json. One server is
// opened as http on this machine, one as https://fleet.example.
import assert from "node:assert/strict";
import { after, before, beforeEach, describe, test } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { startDashboard } from "./support/dashboard.mjs";
import { API_KEY, JOB_ID, startFakeApi, defaultHandler } from "./support/fake-api.mjs";
import { ask, askWhenUp, assertRefused } from "./support/hosts.mjs";
import { h1Count, testid, testids, titleOf } from "./support/html.mjs";
import { PROVIDER, contract, contractError, openBrowser, startLoginApi } from "./support/login-api.mjs";

const PAGES = ["/", "/jobs", `/jobs/${JOB_ID}`, "/workers", "/pools", "/workflows", "/settings"];
const TIMEOUT = { timeout: 180_000 };
const REQUEST_ID = "0b9d1f0e-1111-4222-8333-444455556666";

/** Every secret of a login that must be in no page, address or log line. */
function secretsOf(api) {
  return [
    ...api.state.sessions.keys(),
    ...api.state.starts.flatMap(({ nonce, code_verifier }) => [nonce, code_verifier]),
    ...api.state.requests.map(({ authorization }) => authorization?.replace("Bearer ", "")),
  ].filter(Boolean);
}

function assertNoSecret(text, api, what) {
  for (const secret of secretsOf(api)) assert.equal(text.includes(secret), false, `${what} holds a secret`);
  assert.equal(text.includes("API-MESSAGE-NOT-SHOWN"), false, `${what} repeats the API's message`);
}

function assertProblem(response, problem, origin, next) {
  assert.equal(response.status, 303, response.body);
  const url = new URL(response.location);
  assert.equal(url.origin, origin);
  assert.equal(url.pathname, "/login");
  assert.equal(url.searchParams.get("problem"), problem);
  assert.equal(url.searchParams.get("next"), next ?? null);
}

describe("login on this machine", TIMEOUT, () => {
  let api;
  let dashboard;
  let origin;
  let browser;

  before(async () => {
    api = await startLoginApi();
    dashboard = await startDashboard((base) => ({
      BROWSERFLEET_DASHBOARD_AUTH: "oidc",
      BROWSERFLEET_DASHBOARD_URL: base,
      BROWSERFLEET_DASHBOARD_API_URL: api.url,
    }));
    origin = dashboard.base;
    await askWhenUp(dashboard, "/login", {});
  });
  beforeEach(() => {
    api.state.fail = {};
    browser = openBrowser(ask, dashboard.base, origin);
  });
  after(async () => {
    await dashboard?.stop();
    await api?.close();
  });

  test("login sets the cookie and shows the person", async () => {
    const page = await browser.get("/login?next=%2Fjobs%3Fstatus%3DRUNNING");
    assert.equal(page.status, 200);
    assert.equal(h1Count(page.body), 1);
    assert.equal(titleOf(page.body), "Log in | BrowserFleet");
    assert.match(page.body, /<form (?=[^>]*method="post")[^>]*action="\/auth\/start\?next=%2Fjobs%3Fstatus%3DRUNNING"/);
    assert.equal(api.state.requests.length, 0, "the login page asks the API nothing");

    const started = await browser.post("/auth/start?next=%2Fjobs%3Fstatus%3DRUNNING");
    assert.equal(started.status, 303);
    assert(started.location.startsWith(`${PROVIDER}/authorize?`));
    assert.equal(started.headers["cache-control"], "no-store");
    assert.equal(started.setCookies.length, 2);
    assert.match(started.setCookies[0], /^bf_login=[A-Za-z0-9_-]+; Path=\/; .*Max-Age=600;.* HttpOnly; SameSite=lax$/);

    const state = new URL(started.location).searchParams.get("state");
    const iss = encodeURIComponent(PROVIDER);
    const back = await browser.get(`/auth/callback?code=ada&state=${state}&iss=${iss}&session_state=x`);
    assert.equal(back.status, 303);
    assert.equal(back.location, `${origin}/jobs?status=RUNNING`);
    assert.equal(back.headers["cache-control"], "no-store");
    const [token] = [...api.state.sessions.keys()].slice(-1);
    assert(back.setCookies.includes(`bf_session=${token}; Path=/; HttpOnly; SameSite=lax`), back.setCookies.join("\n"));
    assert.deepEqual([...browser.jar.keys()], ["bf_session"], "the login's own cookie is gone");
    assert.deepEqual(JSON.parse(api.calls("POST", contract.routes.complete.path).at(-1).body), {
      code: "ada",
      nonce: api.state.starts.at(-1).nonce,
      code_verifier: api.state.starts.at(-1).code_verifier,
      iss: PROVIDER,
      tenant: null,
    });

    const { status, body } = await browser.get("/jobs?status=RUNNING");
    assert.equal(status, 200);
    assert.equal(testid(body, "account-name"), "ada@acme.example");
    assert.equal(testid(body, "account-tenant"), "Acme, operator");
    assert.match(body, /acme\.only/);
    assert.match(body, /action="\/auth\/start\?tenant=globex"/);
    assert.match(body, /action="\/auth\/logout"/);
    const menu = /popoverTarget="([^"]+)"/i.exec(body)?.[1];
    assert.match(body, new RegExp(`id="${menu}"[^>]* popover="auto"`), "the button opens the menu, without a script of ours");
  });

  test("each person's calls carry only that person's session", async () => {
    const other = openBrowser(ask, dashboard.base, origin);
    await browser.logIn("ada");
    await other.logIn("bob");
    const tokens = [browser, other].map(({ jar }) => jar.get("bf_session").value);
    assert.notEqual(tokens[0], tokens[1]);
    const from = api.state.requests.length;
    const [ada, bob] = await Promise.all([browser.get("/jobs"), other.get("/jobs")]);
    assert.match(ada.body, /acme\.only/);
    assert.doesNotMatch(ada.body, /globex\.only|bob-at-provider/);
    assert.match(bob.body, /globex\.only/);
    assert.doesNotMatch(bob.body, /acme\.only|ada@acme/);
    assert.equal(testid(bob.body, "account-name"), "bob-at-provider", "without an email the ID is shown");
    assert.doesNotMatch(bob.body, /Switch tenant/);
    const used = new Set(api.state.requests.slice(from).map(({ authorization }) => authorization));
    assert.deepEqual([...used].sort(), tokens.map((token) => `Bearer ${token}`).sort());
  });

  test("the session is in no HTML, RSC payload or log line", async () => {
    await browser.logIn("ada");
    for (const page of [...PAGES, "/login", "/no-such-page"]) {
      for (const headers of [{}, { RSC: "1" }]) {
        const { status, body } = await browser.get(page, { headers });
        assert.equal(status, page === "/no-such-page" ? 404 : 200, `${page} ${JSON.stringify(headers)}`);
        assertNoSecret(body, api, page);
      }
    }
    assert(secretsOf(api).length > 3, "there are secrets to look for");
    assertNoSecret(dashboard.output(), api, "the server's output");
    assert.doesNotMatch(dashboard.output(), /code=ada/, "the provider's code is not logged");
  });

  test("without a session a page leads to the login and back, and asks the API nothing", async () => {
    const from = api.state.requests.length;
    for (const page of [...PAGES, "/no-such-page", "/jobs?status=FAILED"]) {
      for (const dest of ["document", null]) {
        const { status, location, headers } = await browser.get(page, { dest });
        assert.equal(status, 307, page);
        const target = new URL(location, origin);
        assert.equal(target.origin, origin);
        assert.equal(target.pathname, "/login");
        assert.equal(target.searchParams.get("next") ?? "/", page);
        assert.equal(headers["cache-control"], "no-store");
      }
    }
    const junk = await browser.get("/jobs", { headers: { Cookie: "bf_session=junk" } });
    assert.equal(junk.status, 307, "a cookie that cannot be a session is none");
    assert.equal(api.state.requests.length, from);
  });

  test("an ended session shows a link, not a loop", async () => {
    await browser.logIn("ada");
    api.state.sessions.clear();
    const link = /href="\/login\?next=%2Fjobs%3Fstatus%3DRUNNING"/;
    const { status, body } = await browser.get("/jobs?status=RUNNING");
    assert.equal(status, 200, "no redirect");
    assert.equal(testid(body, "problem-kind"), "unauthorized");
    assert.match(body, /Your session has ended/);
    assert.match(body, link);
    assert.equal(testid(body, "account-name"), undefined);
    assert.doesNotMatch(body, /Log out|dashboard key/);
    const login = await browser.get("/login");
    assert.equal(login.status, 200, "the login page does not send somebody with an old cookie away");

    // The page's own refresh after the browser has forgotten the cookie: it says so in place.
    browser.jar.clear();
    const from = api.state.requests.length;
    const refresh = await browser.get("/jobs?status=RUNNING", { dest: "empty", headers: { RSC: "1" } });
    assert.equal(refresh.status, 200);
    assert.match(refresh.body, /Your session has ended/);
    assert.match(refresh.body, /\/login\?next=%2Fjobs%3Fstatus%3DRUNNING/);
    assert.equal(api.state.requests.length, from, "nothing is asked without a session");
  });

  test("the path for the way back comes from the address, not from a header", async () => {
    const { body } = await browser.get("/workers", {
      dest: "empty",
      headers: { "x-dashboard-path": "/evil", "x-middleware-request-x-dashboard-path": "/evil" },
    });
    assert.match(body, /href="\/login\?next=%2Fworkers"/);
    assert.doesNotMatch(body, /evil/);
  });

  test("a callback without its cookie or with another state is refused", async () => {
    const started = await browser.post("/auth/start");
    const state = new URL(started.location).searchParams.get("state");
    const before = api.calls("POST", contract.routes.complete.path).length;

    // The victim of an attacker's link: a good code and state, but of the attacker's browser.
    const victim = openBrowser(ask, dashboard.base, origin);
    assertProblem(await victim.get(`/auth/callback?code=ada&state=${state}`), "restart", origin);
    await victim.post("/auth/start");
    assertProblem(await victim.get(`/auth/callback?code=ada&state=${state}`), "restart", origin);

    for (const query of [
      "code=ada",
      "code=ada&state=",
      `code=ada&state=${state.toLowerCase()}`,
      `code=ada&state=${state}&state=${state}`,
      `code=ada&state=${api.state.starts.at(-1).state}`,
      `error=access_denied&state=other`,
      "",
    ]) {
      const refused = await browser.get(`/auth/callback?${query}`);
      assertProblem(refused, "restart", origin);
      assert.deepEqual(refused.setCookies, [], "a foreign link does not end the login that is under way");
    }
    assert.equal(api.calls("POST", contract.routes.complete.path).length, before, "the API is not asked");
    assert.equal(victim.jar.has("bf_session"), false);

    const done = await browser.get(`/auth/callback?code=ada&state=${state}`);
    assert.equal(done.location, `${origin}/`);
    const token = browser.jar.get("bf_session").value;
    assertProblem(await browser.get(`/auth/callback?code=ada&state=${state}`), "restart", origin);
    assert.equal(api.calls("POST", contract.routes.complete.path).length, before + 1, "the replay does not reach the API");
    assert.equal(browser.jar.get("bf_session").value, token, "and does not change the session");
  });

  test("a callback replayed with its cookie is refused by the API and ends the attempt", async () => {
    const started = await browser.post("/auth/start?next=/workers");
    const kept = browser.jar.get("bf_login");
    const callback = `/auth/callback?code=ada&state=${new URL(started.location).searchParams.get("state")}`;
    await browser.get(callback);
    browser.jar.set("bf_login", kept);
    assertProblem(await browser.get(callback), "failed", origin, "/workers");
    assert.equal(browser.jar.has("bf_login"), false);
  });

  test("a callback with an error, without a code or with two never reaches the API", async () => {
    const before = api.calls("POST", contract.routes.complete.path).length;
    for (const [query, problem] of [
      ["error=access_denied&error_description=PROVIDER-TEXT", "cancelled"],
      ["error=server_error&code=ada", "failed"],
      ["error=access_denied&error=x", "failed"],
      ["", "failed"],
      ["code=", "failed"],
      ["code=ada&code=bob", "failed"],
      [`code=ada&iss=${PROVIDER}&iss=${PROVIDER}`, "failed"],
    ]) {
      const started = await browser.post("/auth/start");
      const state = new URL(started.location).searchParams.get("state");
      const refused = await browser.get(`/auth/callback?state=${state}&${query}`);
      assertProblem(refused, problem, origin);
      assert.equal(browser.jar.has("bf_login"), false, "the attempt is over");
      assert.equal(browser.jar.has("bf_session"), false);
      assert.doesNotMatch(refused.location, /PROVIDER-TEXT/);
    }
    assert.equal(api.calls("POST", contract.routes.complete.path).length, before);
  });

  test("the return address stays on the dashboard", async () => {
    for (const next of ["//evil.example", "/\\evil.example", "https://evil.example", "/.//evil.example", "/auth/logout"]) {
      const { body } = await browser.get(`/login?${new URLSearchParams({ next })}`);
      assert.match(body, /action="\/auth\/start"/, next);
      const { location } = await browser.logIn("ada", { next });
      assert.equal(location, `${origin}/`, next);
    }
  });

  test("a POST from another site is refused and does nothing", async () => {
    await browser.logIn("ada");
    const from = api.state.requests.length;
    for (const path of ["/auth/start", "/auth/start?tenant=globex", "/auth/logout"]) {
      for (const foreign of ["https://evil.example", "null", null, origin.replace("127.0.0.1", "localhost")]) {
        const refused = await browser.post(path, { from: foreign });
        assert.equal(refused.status, 403, `${path} from ${foreign}`);
        assert.deepEqual(refused.setCookies, []);
        assert.match(refused.body, /^This was not sent by the dashboard at /);
      }
      assert.equal((await browser.get(path)).status, 405, `${path} is not a link`);
    }
    assert.equal(api.state.requests.length, from);
    assert.equal(testid((await browser.get("/")).body, "account-name"), "ada@acme.example", "still logged in");
  });

  test("logout ends the session in the API, then the cookie", async () => {
    await browser.logIn("ada");
    const token = browser.jar.get("bf_session").value;
    const out = await browser.post("/auth/logout");
    assert.equal(out.status, 303);
    assert.equal(out.location, `${origin}/login?notice=logged_out`);
    assert.equal(api.state.sessions.has(token), false);
    assert.equal(browser.jar.size, 0);
    const page = await browser.get("/login?notice=logged_out");
    assert.match(testid(page.body, "login-notice"), /^You are logged out/);
    assert.equal((await browser.post("/auth/logout")).location, `${origin}/login?notice=logged_out`, "twice is harmless");
  });

  test("a logout that the API does not confirm says so and still forgets the cookie", async () => {
    await browser.logIn("ada");
    api.state.fail.logout = () => ({ status: 500, body: {} });
    const out = await browser.post("/auth/logout");
    assert.equal(out.location, `${origin}/login?notice=logged_out_here`);
    assert.equal(browser.jar.size, 0);
    assert.match(testid((await browser.get("/login?notice=logged_out_here")).body, "login-notice"), /did not confirm/);
  });

  test("choosing another tenant is a new login that ends the old session", async () => {
    await browser.logIn("ada");
    const former = browser.jar.get("bf_session").value;
    const { location } = await browser.logIn("ada", { tenant: "globex" });
    assert.equal(location, `${origin}/`);
    assert.equal(JSON.parse(api.calls("POST", contract.routes.complete.path).at(-1).body).tenant, "globex");
    assert.equal(api.state.sessions.has(former), false);
    const { body } = await browser.get("/jobs");
    assert.equal(testid(body, "account-tenant"), "Globex, operator");
    assert.match(body, /globex\.only/);
    assert.match(body, /action="\/auth\/start\?tenant=acme"/);

    // Refused: the session of before goes on.
    const refused = await browser.logIn("bob", { tenant: "acme" });
    assertProblem(refused, "refused", origin);
    assert.equal(testid((await browser.get("/jobs")).body, "account-tenant"), "Globex, operator");
  });

  test("somebody without access sees their own ID and nothing else", async () => {
    api.state.fail.complete = () => contractError("LOGIN_REFUSED", REQUEST_ID);
    const refused = await browser.logIn("ada", { next: "/workers" });
    assertProblem(refused, "refused", origin, "/workers");
    assert.equal(new URL(refused.location).searchParams.get("ref"), REQUEST_ID);
    assert.doesNotMatch(refused.location, /1076915035/, "the ID is not in the address");
    assert.equal(browser.jar.has("bf_session"), false);
    const { flags } = browser.jar.get("bf_refused");
    assert.equal(flags.httponly, true);
    assert.equal(flags["max-age"], "600");

    const { body } = await browser.get(new URL(refused.location).pathname + new URL(refused.location).search);
    assert.match(testid(body, "login-problem"), /^You have no access\./);
    assert.equal(testid(body, "login-subject"), "1076915035");
    assert.match(body, new RegExp(REQUEST_ID));
    assert.doesNotMatch(body, /acme|globex/i);
    assert.equal(testid((await browser.get("/login")).body, "login-subject"), undefined, "only beside the refusal");
    const busy = await browser.get("/login?problem=busy");
    assert(testid(busy.body, "login-problem"));
    assert.equal(testid(busy.body, "login-subject"), undefined, "not beside another problem");
    await browser.post("/auth/start");
    assert.equal(browser.jar.has("bf_refused"), false, "the next login forgets it");
  });

  test("every error of the API has its own words and gives no session", async () => {
    for (const [code, problem] of [
      ["LOGIN_NOT_CONFIGURED", "off"],
      ["LOGIN_FAILED", "failed"],
      ["PROVIDER_UNAVAILABLE", "provider"],
      ["LOGIN_BUSY", "busy"],
      ["VALIDATION_ERROR", "api"],
    ]) {
      for (const route of ["start", "complete"].filter((name) => contract.routes[name].errors.includes(code))) {
        api.state.fail = { [route]: () => contractError(code, REQUEST_ID) };
        const refused =
          route === "start" ? await browser.post("/auth/start?next=/pools") : await browser.logIn("ada", { next: "/pools" });
        assertProblem(refused, problem, origin, "/pools");
        assert.equal(browser.jar.has("bf_session"), false);
        const { body } = await browser.get(refused.location.slice(origin.length));
        assert(testid(body, "login-problem"), `${code} has a text`);
        assertNoSecret(body, api, code);
      }
    }
    // Answers the contract does not know, and redirects, which would carry the code elsewhere.
    for (const strange of [
      { status: 500, body: {} },
      { status: 200, body: { session_token: "junk" } },
      { status: 201, body: contract.routes.complete.ok.body },
      { status: 307, headers: { Location: "/api/v1/elsewhere" }, body: {} },
      { status: 403, body: { error: { code: "LOGIN_REFUSED<script>" } } },
    ]) {
      api.state.fail = { complete: () => strange };
      assertProblem(await browser.logIn("ada"), "api", origin);
      assert.equal(browser.jar.has("bf_session"), false);
    }
    assert.equal(api.calls("POST", "/api/v1/elsewhere").length, 0, "no redirect is followed");
    api.state.fail = {
      start: () => ({ ...contract.routes.start.ok, body: { ...contract.routes.start.ok.body, authorization_url: "http://login.example/" } }),
    };
    const plain = await browser.post("/auth/start");
    assertProblem(plain, "api", origin);
    assert.equal(browser.jar.size, 0, "no unencrypted way to the provider");
  });

  test("a session follows no redirect of the API", async () => {
    const from = api.state.requests.length;
    const elsewhere = () => ({ status: 307, headers: { Location: "/api/v1/elsewhere" }, body: {} });
    await browser.logIn("ada");
    api.state.fail = { session: elsewhere, logout: elsewhere };
    assert.equal(testid((await browser.get("/jobs")).body, "account-name"), undefined);
    assert.equal((await browser.post("/auth/logout")).location, `${origin}/login?notice=logged_out_here`);
    const paths = api.state.requests.slice(from).map(({ method, path }) => `${method} ${path}`);
    assert(paths.includes(`GET ${contract.routes.session.path}`) && paths.includes(`DELETE ${contract.routes.logout.path}`));
    assert.equal(paths.some((path) => path.endsWith("/elsewhere")), false, paths.join());
  });

  test("a login waits longer than the API gives the provider", async () => {
    api.state.fail.complete = async () => {
      await delay(6_000);
      return contract.routes.complete.ok;
    };
    assert.equal((await browser.logIn("ada")).location, `${origin}/`);
    assert.equal(browser.jar.get("bf_session").value, contract.routes.complete.ok.body.session_token);
  });

  test("the login routes answer to no foreign host name", async () => {
    const from = api.state.requests.length;
    for (const [path, method] of [
      ["/login", "GET"],
      ["/auth/start", "POST"],
      ["/auth/callback?code=ada&state=x", "GET"],
      ["/auth/logout", "POST"],
    ]) {
      const refused = await ask(dashboard.base, path, { host: "evil.example", method, headers: { Origin: origin } });
      assertRefused(refused, `${method} ${path}`);
      assert.equal(refused.headers["set-cookie"], undefined);
    }
    assert.equal(api.state.requests.length, from);
  });

  test("the login page shows only its own words", async () => {
    for (const query of [
      "problem=EVIL&notice=EVIL&ref=EVIL",
      "problem=constructor&notice=toString",
      "problem=busy&problem=EVIL&notice=EVIL",
      "problem=busy&ref=EVIL",
      "problem=refused&subject=EVIL",
    ]) {
      const { status, body } = await browser.get(`/login?${query}`, { headers: { Cookie: "bf_refused=%3Cb%3E%C3%BC" } });
      assert.equal(status, 200);
      assert.equal(h1Count(body), 1);
      assert.equal(testids(body, "login-notice").length, 0);
      assert.equal(testid(body, "login-subject"), undefined, query);
      assert.doesNotMatch(body.replace(/<script[\s\S]*?<\/script>/g, ""), /EVIL/, query);
    }
  });

  test("a role that may not read a page is told so, and an unknown person still can log out", async () => {
    await browser.logIn("ada");
    api.state.fail = {
      data: (url) => (url.pathname === "/api/v1/workflows" ? { status: 403, body: { error: { code: "INSUFFICIENT_SCOPE" } } } : undefined),
      session: () => ({ status: 500, body: {} }),
    };
    const { body } = await browser.get("/workflows");
    assert.equal(testid(body, "problem-kind"), "forbidden");
    assert.match(body, /Your role does not allow this page/);
    assert.equal(testid(body, "account-name"), undefined);
    assert.match(body, /action="\/auth\/logout"/);
  });

  test("the fake API saw only what the contract allows", () => {
    assert.deepEqual(api.state.violations, []);
  });
});

describe("login behind https", TIMEOUT, () => {
  const origin = "https://fleet.example";
  let api;
  let dashboard;

  before(async () => {
    api = await startLoginApi();
    dashboard = await startDashboard({
      BROWSERFLEET_DASHBOARD_AUTH: "oidc",
      BROWSERFLEET_DASHBOARD_URL: origin,
      BROWSERFLEET_DASHBOARD_API_URL: api.url,
    });
    await askWhenUp(dashboard, "/login", { host: "fleet.example" });
  });
  after(async () => {
    await dashboard?.stop();
    await api?.close();
  });

  test("the cookies are __Host-, Secure, HttpOnly and Lax, also when they are removed", async () => {
    const browser = openBrowser(ask, dashboard.base, origin);
    const first = await browser.get("/jobs");
    assert.equal(first.location, `${origin}/login?next=%2Fjobs`);
    const started = await browser.post("/auth/start?next=/jobs");
    const state = new URL(started.location).searchParams.get("state");
    const back = await browser.get(`/auth/callback?code=ada&state=${state}`);
    assert.equal(back.location, `${origin}/jobs`);
    assert.deepEqual([...browser.jar.keys()], ["__Host-bf_session"]);
    assert.equal(testid((await browser.get("/jobs")).body, "account-name"), "ada@acme.example");
    const out = await browser.post("/auth/logout");
    assert.equal(out.location, `${origin}/login?notice=logged_out`);
    assert.equal(browser.jar.size, 0);
    const lines = [started, back, out].flatMap(({ setCookies }) => setCookies);
    assert(lines.length >= 7);
    for (const line of lines) {
      assert.match(line, /^__Host-bf_(session|login|refused)=/);
      for (const flag of ["Path=/", "Secure", "HttpOnly", "SameSite=lax"]) assert(line.split("; ").includes(flag), `${flag}: ${line}`);
      assert.doesNotMatch(line, /Domain=/i);
    }
  });

  test("a cookie without __Host- counts for nothing, and another origin is foreign", async () => {
    const browser = openBrowser(ask, dashboard.base, origin);
    await browser.logIn("ada");
    const token = browser.jar.get("__Host-bf_session").value;
    const planted = await openBrowser(ask, dashboard.base, origin).get("/jobs", { headers: { Cookie: `bf_session=${token}` } });
    assert.equal(planted.status, 307);
    for (const from of ["http://fleet.example", "https://sub.fleet.example", dashboard.base]) {
      assert.equal((await browser.post("/auth/logout", { from })).status, 403, from);
    }
  });

  test("an API that is down stops the login with words and loses no cookie", async () => {
    const browser = openBrowser(ask, dashboard.base, origin);
    await browser.logIn("ada");
    const started = await browser.post("/auth/start");
    const state = new URL(started.location).searchParams.get("state");
    assert.deepEqual(api.state.violations, []);
    await api.close();
    assertProblem(await browser.get(`/auth/callback?code=ada&state=${state}`), "api", origin);
    assertProblem(await browser.post("/auth/start"), "api", origin);
    const page = await browser.get("/jobs");
    assert.equal(page.status, 200);
    assert.equal(testid(page.body, "problem-kind"), "unreachable");
    assert.doesNotMatch(page.body, /ECONNREFUSED|\n\s+at /);
    assert.equal(browser.jar.has("__Host-bf_session"), true, "the session goes on when the API is back");
    assertNoSecret(page.body, api, "the page");
    assertNoSecret(dashboard.output(), api, "the server's output");
    const out = await browser.post("/auth/logout");
    assert.equal(out.location, `${origin}/login?notice=logged_out_here`);
    assert.equal(browser.jar.size, 0);
  });
});

test("login mode never falls back to the key", TIMEOUT, async () => {
  const api = await startFakeApi(defaultHandler);
  const dashboard = await startDashboard((base) => ({
    BROWSERFLEET_DASHBOARD_AUTH: "oidc",
    BROWSERFLEET_DASHBOARD_URL: base,
    BROWSERFLEET_DASHBOARD_API_URL: api.url,
    BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
  }));
  try {
    for (const page of [...PAGES, "/login"]) {
      const { status, body } = await dashboard.get(page);
      assert.equal(status, 200, page);
      assert.equal(testid(body, "problem-kind"), "config", page);
      assert.match(body, /Remove the key/);
      assert.equal(body.includes(API_KEY), false);
    }
    const started = await ask(dashboard.base, "/auth/start", { method: "POST", headers: { Origin: dashboard.base } });
    assert.equal(started.status, 500);
    assert.equal(api.state.requests.length, 0);
  } finally {
    await dashboard.stop();
    await api.close();
  }
});

test("without login the dashboard has no login page and no account, and uses its key", TIMEOUT, async () => {
  const api = await startFakeApi(defaultHandler);
  const dashboard = await startDashboard({ BROWSERFLEET_DASHBOARD_API_URL: api.url, BROWSERFLEET_DASHBOARD_API_KEY: API_KEY });
  try {
    const cookie = { Cookie: `bf_session=${contract.routes.complete.ok.body.session_token}` };
    await dashboard.get("/");
    const { status, body } = await ask(dashboard.base, "/", { headers: cookie });
    assert.equal(status, 200);
    assert.doesNotMatch(body, /Log out|class="account"/);
    assert.equal((await dashboard.get("/login")).status, 404);
    for (const [path, method] of [["/auth/start", "POST"], ["/auth/logout", "POST"], ["/auth/callback?code=a&state=b", "GET"]]) {
      const answer = await ask(dashboard.base, path, { method, headers: { Origin: dashboard.base, ...cookie } });
      assert.equal(answer.status, 404, path);
      assert.equal(answer.headers["set-cookie"], undefined);
    }
    assert.deepEqual(api.state.violations, [], "only the key is used");
    assert.equal(api.state.requests.some(({ path }) => path.includes("/auth/")), false);
  } finally {
    await dashboard.stop();
    await api.close();
  }
});
