// API keys that administrators make and revoke: the rules and words from the sources, and the page and the routes
// against an API that follows login-contract.json. What the form does in a browser (the key is gone on leaving, typed
// text under a refresh, copying) needs a browser and is not covered here.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { after, before, beforeEach, describe, test } from "node:test";
import { NOT_KNOWN, createFormSender } from "../app/lib/actions.ts";
import {
  CANNOT_REVOKE,
  KEY_LOST,
  LONGEST_DAYS,
  NEW_KEY,
  REVOKED,
  aboutKey,
  givable,
  keyChoices,
  keyRevoking,
  orderKeys,
  parseKeyRequest,
  parseRevoke,
  readKey,
  scopeWords,
  secretOf,
  withAnswer,
} from "../app/lib/key-form.ts";
import { startDashboard } from "./support/dashboard.mjs";
import { API_KEY, KEY_ID, MISSING_ID, apiKey, makeHandler, many, startFakeApi } from "./support/fake-api.mjs";
import { ask, askWhenUp } from "./support/hosts.mjs";
import { testid, testids, visibleText } from "./support/html.mjs";
import { NEVER_GIVEN, ROLE_SCOPES, contract, openBrowser, startLoginApi } from "./support/login-api.mjs";

const TIMEOUT = { timeout: 180_000 };
const DAY = 86_400_000;
const offered = givable(ROLE_SCOPES.admin);
const wanted = { name: "nightly", role: "viewer", scopes: null, days: 30 };
const NEED_LOGIN = "API keys are shown here only to administrators who log in, and this dashboard has no login.";

test("what is offered is what the person has, without what no key of a person can have", () => {
  assert.deepEqual([...offered].sort(), ROLE_SCOPES.admin.filter((scope) => !NEVER_GIVEN.includes(scope)).sort());
  const everything = [...ROLE_SCOPES.admin, "trace:read", "result:read", "brand:new"];
  assert.deepEqual(givable(everything).filter((scope) => [...NEVER_GIVEN, "brand:new"].includes(scope)), []);
  assert.deepEqual(givable([]), []);

  // Every permission the API knows is either offered or left out on purpose.
  const source = readFileSync(new URL("../../api/browserfleet_api/scopes.py", import.meta.url), "utf8");
  const all = [.../^SCOPES = \(([^)]*)\)/m.exec(source)[1].matchAll(/"([a-z:]+)"/g)].map(([, scope]) => scope);
  assert.deepEqual(all.filter((scope) => !givable(all).includes(scope)).sort(), [...NEVER_GIVEN].sort());
  for (const scope of all) assert.notEqual(scopeWords(scope), scope, `${scope} has words`);
});

test("the role admin is not a choice, and restricted results are named only where they exist", () => {
  assert.deepEqual(keyChoices(offered).map(({ can }) => can), ["viewer", "operator", "scopes"]);
  assert.doesNotMatch(keyChoices(["job:read"])[1].label, /restricted results/);
  assert.match(keyChoices(["result:read"])[1].label, /see restricted results/);
});

test("a key needs a name, something it may do and an end below 90 days", () => {
  assert.equal(NEW_KEY.days, "30");
  assert(LONGEST_DAYS < 90);
  const read = (changes) => readKey({ ...NEW_KEY, name: " nightly ", ...changes }, offered);
  assert.deepEqual(read({}), { key: wanted });
  assert.deepEqual(read({ can: "scopes", scopes: ["job:write", "job:read", "key:write"] }).key.scopes, ["job:read", "job:write"]);
  assert.match(read({ can: "scopes", scopes: [] }).wrong[0], /at least one thing/);
  assert.match(read({ name: " " }).wrong[0], /needs a name/);
  for (const days of ["", "0", "90", "-1", "1.5", "never"]) assert.match(read({ days }).wrong[0], /1 to 89 days/, days);
});

test("only what the form can send is taken from a browser", () => {
  assert.deepEqual(parseKeyRequest(wanted), wanted);
  const chosen = { ...wanted, role: null, scopes: ["job:read"] };
  assert.deepEqual(parseKeyRequest(chosen), chosen);
  for (const wrong of [
    null, [], {}, { ...wanted, more: 1 }, { ...wanted, role: "admin" }, { ...wanted, role: null }, { ...wanted, name: "" },
    { ...wanted, days: 90 }, { ...wanted, days: 0 }, { ...wanted, days: null }, { ...wanted, days: "30" }, { ...chosen, role: "viewer" },
    { ...chosen, scopes: [] }, { ...chosen, scopes: ["job:read", "job:read"] },
    ...NEVER_GIVEN.map((scope) => ({ ...chosen, scopes: ["job:read", scope] })), { ...chosen, scopes: ["toString"] },
  ]) {
    assert.equal(parseKeyRequest(wrong), undefined, JSON.stringify(wrong));
  }
  assert.equal(parseRevoke({ action: "revoke" }), true);
  for (const wrong of [null, {}, { action: "rotate" }, { action: "revoke", more: 1 }]) assert.equal(parseRevoke(wrong), undefined);
});

test("only something that can be a key is shown as one", () => {
  assert.equal(secretOf({ secret: "bf_abc-DEF_123" }), "bf_abc-DEF_123");
  for (const wrong of [undefined, null, {}, { secret: 1 }, { secret: "" }, { secret: "bf_" }, { secret: "bf_a b" }, { secret: "x" }]) {
    assert.equal(secretOf(wrong), undefined, JSON.stringify(wrong));
  }
});

test("a key that can do more than the person has no button, and one that ended has none either", () => {
  const revoking = (changes, held = ROLE_SCOPES.admin) => keyRevoking(apiKey(changes), held);
  const { offer } = revoking({});
  assert.match(offer.question, /“nightly”/);
  assert.match(offer.told.join(" "), /starts with bf_Xk2p9QvLw0RtA.*cannot be undone/);
  assert.deepEqual([offer.path, offer.body, offer.bad], [`/actions/keys/${KEY_ID}`, { action: "revoke" }, true]);
  assert.equal(revoking({ scopes: ["job:read", "trace:read"] }), "command line");
  assert.equal(revoking({ scopes: null }), "command line", "what it may do is not known");
  for (const status of ["expired", "revoked"]) assert.equal(revoking({ status }), null, status);
  assert.equal(revoking({}, ROLE_SCOPES.operator), null);
});

test("working keys come first, and the newest first", () => {
  const keys = [["old", "active"], ["gone", "revoked"], ["new", "active"], ["late", "expired"]].map(([id, status]) => ({ id, status }));
  assert.deepEqual(orderKeys(keys).map(({ id }) => id), ["new", "old", "late", "gone"]);
});

test("an answer names its key, and every key keeps its own", () => {
  const done = aboutKey("nightly", "bf_abc", { outcome: "done", message: REVOKED });
  assert.deepEqual(done, { outcome: "done", message: "About the key “nightly”, which starts with bf_abc: Done: the key is revoked." });
  assert.match(aboutKey("nightly", null, NOT_KNOWN).message, /^About the key “nightly”: It is not known.*list-api-keys shows its state\.$/);
  const ended = { outcome: "ended", message: "m", login: "/login" };
  assert.equal(aboutKey("n", null, ended).login, "/login", "the way back in stays");

  // Two keys can be revoked at once: the second answer must not take the place of the first.
  const both = withAnswer(withAnswer([], "a", done), "b", NOT_KNOWN);
  assert.deepEqual(both, [{ id: "b", answer: NOT_KNOWN }, { id: "a", answer: done }]);
  assert.deepEqual(withAnswer(both, "a", NOT_KNOWN).map(({ id }) => id), ["a", "b"], "one for each key");
  assert.deepEqual(withAnswer(both, "b", null), [{ id: "a", answer: done }], "asking again takes back only its own");
});

test("the answer to a revoke is handed to the place above the list, and kept in memory only", () => {
  const read = (name) => readFileSync(new URL(`../app/${name}`, import.meta.url), "utf8");
  const answers = read("components/key-answers.tsx");
  assert.match(answers, /<Actions offers=\{offers\} onAnswer=/);
  assert.doesNotMatch(answers, /localStorage|sessionStorage|document\.cookie|history\.|searchParams|console\.|router\./);
  assert.doesNotMatch(read("settings/keys/page.tsx"), /<Actions\b/, "a row that holds its answer loses it when it goes");
});

test("two clicks make one key", async () => {
  let requests = 0;
  let finish;
  const send = createFormSender(() => {
    requests += 1;
    return new Promise((resolve) => (finish = resolve));
  });
  const first = send({ path: "/actions/keys", body: wanted });
  assert.equal(send({ path: "/actions/keys", body: wanted }), null);
  finish({ json: async () => ({ outcome: "done", message: "m", secret: "bf_x" }) });
  const { answer, raw } = await first;
  assert.deepEqual(answer, { outcome: "done", message: "m" }, "the key is in no message");
  assert.equal(secretOf(raw), "bf_x");
  assert.equal(requests, 1);
});

test("the form keeps the key in its own memory only", () => {
  const source = readFileSync(new URL("../app/components/key-form.tsx", import.meta.url), "utf8");
  assert.doesNotMatch(source, /localStorage|sessionStorage|document\.cookie|history\.|searchParams|console\.|router\./);
  assert.match(source, /addEventListener\("pagehide", forget\)/);
});

describe("the page and the routes, with login", TIMEOUT, () => {
  let api;
  let dashboard;
  let browser;
  const data = () => api.state.tenants.acme.handler.data;
  const send = (body, { path = "/actions/keys", headers, ...options } = {}) =>
    browser.post(path, {
      dest: "empty",
      body: typeof body === "string" ? body : JSON.stringify(body),
      headers: { "Content-Type": "application/json", "Sec-Fetch-Site": "same-origin", ...headers },
      ...options,
    });
  const REVOKE = { path: `/actions/keys/${KEY_ID}` };
  const revoke = { action: "revoke" };
  const refuse = (status, code) => () => ({ status, body: { error: { code, message: "API-MESSAGE-NOT-SHOWN" } } });
  const changes = () => api.state.requests.filter(({ method }) => method !== "GET");
  const keyReads = () => api.state.requests.filter(({ method, path }) => method === "GET" && path === "/api/v1/api-keys");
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
    Object.assign(api.state, { fail: {}, violations: [], secrets: [] });
    data().keys = [apiKey()];
    await open("cleo");
  });
  after(async () => {
    await dashboard?.stop();
    await api?.close();
  });

  test("an administrator sees the keys and the form, which says before that the key is shown once", async () => {
    assert.match((await browser.get("/settings")).body, /href="\/settings\/keys"/);
    assert.equal(keyReads().length, 0, "Settings asks nothing about keys");
    data().keys = [
      apiKey({ name: "strong", scopes: ["trace:read"], expires_at: null, last_used_at: "2026-12-20T09:00:00Z" }),
      apiKey({ id: MISSING_ID, name: "gone", status: "revoked" }),
      apiKey({ id: KEY_ID.replace("b", "c"), name: "newest" }),
    ];
    const { body } = await browser.get("/settings/keys");
    assert.deepEqual(testids(body, "key-name"), ["newest", "strong", "gone"]);
    assert.deepEqual(testids(body, "key-state"), ["works", "works", "revoked"]);
    assert.equal(testid(body, "key-scopes"), "May see jobs and their files; submit, cancel and retry jobs.");
    assert.match(testids(body, "key-times")[0], /Never used\. End: 2027-01-14 09:00:00 UTC\.$/);
    assert.match(testids(body, "key-times")[1], /Has no end\.$/);
    assert.equal((body.match(/data-action="revoke"/g) ?? []).length, 1);
    assert.equal(testids(body, "key-command-line").length, 1);
    assert.match(testid(body, "key-command-line"), /for the command line/);
    assert.match(testid(body, "key-once"), /shown once.*nobody can show it again/s);
    assert.match(body, /<input type="radio"[^>]*value="viewer"/);
    assert.match(body, /<input type="radio"[^>]*value="operator"/);
    assert.doesNotMatch(body, /value="admin"/);
    const main = /<main[\s\S]*<\/main>/.exec(body)[0];
    assert.doesNotMatch(main, /<input[^>]* name=/, "nothing typed can get into an address");

    // What the form may offer is worked out on the server, so what is refused is not even in the payload.
    const { body: tree } = await browser.get("/settings/keys", { dest: "empty", headers: { RSC: "1" } });
    assert.deepEqual(JSON.parse(/"offered":(\[[^\]]*\])/.exec(tree)[1]), offered);
  });

  test("an operator and a viewer are told who may, and the API is not asked for keys", async () => {
    for (const [person, role] of [["ada", "operator"], ["bob", "viewer"]]) {
      await open(person);
      const settings = (await browser.get("/settings")).body;
      assert.equal(testid(settings, "setting-keys"), `Only administrators see them. Your role is ${role}.`);
      assert.doesNotMatch(settings, /href="\/settings\/keys"/);
      const { body } = await browser.get("/settings/keys");
      assert.equal(testid(body, "look-only"), `Only administrators make and revoke keys. Your role is ${role}.`);
      assert.doesNotMatch(body, /data-testid="(?:key-form|key-name)"|data-action=/);
      assert.equal(keyReads().length, 0, person);
    }
  });

  test("the new key is in one answer that nobody may store, and nowhere else", async () => {
    const session = browser.jar.get("bf_session").value;
    const before = Date.now();
    const { status, body, headers, setCookies, location } = await send(wanted);
    assert.equal(status, 200, body);
    assert.equal(headers["cache-control"], "no-store");
    const [secret] = api.state.secrets;
    const answer = JSON.parse(body);
    assert.deepEqual(answer, { outcome: "done", message: "Done: you made the key.", secret });
    assert.deepEqual([setCookies, location], [[], undefined]);

    const [sent, ...more] = changes();
    assert.equal(more.length, 0);
    assert.deepEqual([sent.method, sent.path, sent.authorization], ["POST", "/api/v1/api-keys", `Bearer ${session}`]);
    const { expires_at, ...rest } = JSON.parse(sent.body);
    assert.deepEqual(rest, { name: "nightly", role: "viewer" }, "a role or permissions, never both");
    assert(Date.parse(expires_at) >= before + 30 * DAY && Date.parse(expires_at) <= Date.now() + 30 * DAY);

    for (const page of ["/settings/keys", "/settings", "/"]) {
      for (const options of [{}, { dest: "empty", headers: { RSC: "1" } }]) {
        assert.equal((await browser.get(page, options)).body.includes(secret), false, page);
      }
    }
    assert.match((await browser.get("/settings/keys")).body, new RegExp(secret.slice(0, 16)), "it is in the list by its first characters");
    assert.equal(dashboard.output().includes(secret), false, "it is in no log line");
    assert.equal(api.state.requests.some(({ path, search }) => (path + search).includes(secret)), false);
    assert.deepEqual(api.state.violations, []);
  });

  test("chosen permissions are sent as they are, up to the longest time", async () => {
    const { body } = await send({ name: "ci", role: null, scopes: ["job:read", "job:write"], days: LONGEST_DAYS });
    assert.equal(JSON.parse(body).outcome, "done", "the API takes the longest time offered");
    assert.deepEqual(JSON.parse(changes()[0].body).scopes, ["job:read", "job:write"]);
    assert.equal("role" in JSON.parse(changes()[0].body), false);
  });

  test("a refused permission or end has its own words, and an older API too", async () => {
    for (const [code, words] of [
      ["API_KEY_SCOPE_NOT_HELD", /^Your role may not give a key all of this.*Nothing was made/],
      ["API_KEY_EXPIRY_NOT_ALLOWED", /more than 90 days.*Choose fewer days.*Nothing was made/],
      ["API_KEY_REQUIRED", /^This BrowserFleet API does not let people do this yet, only API keys\./],
      ["INSUFFICIENT_SCOPE", /^Your role does not allow this/],
    ]) {
      api.state.fail.change = refuse(403, code);
      const { status, body } = await send(wanted);
      assert.equal(status, 403, code);
      assert.equal(JSON.parse(body).outcome, "refused", code);
      assert.match(JSON.parse(body).message, words, code);
      assert.equal(body.includes("API-MESSAGE") || body.includes(code), false, code);
    }
    api.state.fail = { data: (url) => (url.pathname === "/api/v1/api-keys" ? refuse(403, "API_KEY_REQUIRED")() : undefined) };
    assert.match(visibleText((await browser.get("/settings/keys")).body), /does not show this to people who log in yet, only to API keys/);
  });

  test("an answer that is lost, or holds no key, says that one may have been made", async () => {
    for (const lost of [{ status: 503, body: {} }, { status: 201, body: {} }, { status: 201, body: { secret: 1 } }]) {
      api.state.requests = [];
      api.state.fail.change = () => lost;
      const { status, body } = await send(wanted);
      assert.deepEqual([status, JSON.parse(body)], [502, KEY_LOST]);
      assert.equal(changes().length, 1, "never repeated by itself");
    }
    assert.equal(KEY_LOST.message, "A key may have been made. If it is in the list, revoke it and make another.");
  });

  test("a key is revoked once, and one that can do more than the person is left alone", async () => {
    let answer = await send(revoke, REVOKE);
    assert.deepEqual([answer.status, JSON.parse(answer.body).outcome], [200, "done"]);
    assert.deepEqual(changes().map(({ method, path, body }) => [method, path, body]), [["POST", `/api/v1/api-keys/${KEY_ID}/revoke`, ""]]);
    assert.equal(data().keys[0].status, "revoked");

    data().keys = [apiKey({ scopes: ["trace:read"] })];
    answer = await send(revoke, REVOKE);
    assert.deepEqual([answer.status, JSON.parse(answer.body).message], [403, CANNOT_REVOKE]);
    assert.equal(data().keys[0].status, "active");
    data().keys = [];
    assert.match(JSON.parse((await send(revoke, REVOKE)).body).message, /not known here any more/);
    api.state.fail.change = () => ({ status: 500, body: {} });
    assert.deepEqual(JSON.parse((await send(revoke, REVOKE)).body), NOT_KNOWN);
    assert.deepEqual(api.state.violations, []);
  });

  test("a hand-made request without the right makes and revokes nothing", async () => {
    await open("ada");
    for (const [body, options] of [[wanted], [revoke, REVOKE]]) {
      const answer = await send(body, options);
      assert.deepEqual([answer.status, JSON.parse(answer.body).message], [403, "Your role does not allow this. Nothing was changed."]);
    }
    assert.deepEqual([api.state.secrets, data().keys], [[], [apiKey()]]);
  });

  test("another website cannot make or revoke a key, and what the form cannot send is refused here", async () => {
    for (const [body, options] of [[wanted, {}], [revoke, REVOKE]]) {
      for (const from of ["https://evil.example", null, "null"]) assert.equal((await send(body, { ...options, from })).status, 403, String(from));
      assert.equal((await send(body, { ...options, headers: { "Sec-Fetch-Site": "same-site" } })).status, 403);
      assert.equal((await send(body, { ...options, headers: { "Content-Type": "text/plain" } })).status, 415);
      assert.equal((await browser.get(options.path ?? "/actions/keys")).status, 405);
      assert.equal((await send({ ...body, more: 1 }, options)).status, 400);
    }
    for (const wrong of [{ role: "admin" }, { role: null, scopes: ["key:write"] }, { role: null, scopes: ["worker:provision"] }, { days: 90 }]) {
      assert.equal((await send({ ...wanted, ...wrong })).status, 400, JSON.stringify(wrong));
    }
    assert.equal((await send(revoke, { path: "/actions/keys/..%2Fjobs" })).status, 400);
    assert.equal(api.state.requests.length, 0);
  });

  test("the form keeps its place when the list or the person cannot be read", async () => {
    // As with the other forms: that the browser then keeps what is in it is React's part.
    const place = async () => {
      const { body } = await browser.get("/settings/keys", { dest: "empty", headers: { RSC: "1" } });
      return (body.match(/\["\$","\$L[0-9a-f]+",null,\{"may":(?:true|false),"offered":/g) ?? []).length;
    };
    assert.equal(await place(), 1);
    api.state.fail.data = () => ({ status: 500, body: {} });
    assert.equal(await place(), 1);
    api.state.fail = { session: () => ({ status: 500, body: {} }) };
    assert.equal(await place(), 1);
    // Not knowing the person is no change of a key: an open question must not say so.
    const { body } = await browser.get("/settings/keys", { dest: "empty", headers: { RSC: "1" } });
    assert.match(body, /"offers":null/);
    assert.doesNotMatch(body, /"offers":\[/);
  });

  test("a session that has ended leads to the login and back, and nothing is made", async () => {
    api.state.sessions.clear();
    const { status, body } = await send(wanted);
    assert.equal(status, 401);
    assert.deepEqual([JSON.parse(body).outcome, JSON.parse(body).login], ["ended", "/login?next=%2Fsettings%2Fkeys"]);
    assert.deepEqual(api.state.secrets, []);
    assert.match(visibleText((await browser.get("/settings/keys")).body), /Your session has ended/);
  });

  test("with more keys than one answer holds, the newest is still at the top", async () => {
    data().keys = many(1001, ({ id, index }) => apiKey({ id, name: `key-${index}` }));
    const { body } = await browser.get("/settings/keys");
    assert.deepEqual(keyReads().map(({ search }) => search), ["?limit=1000", "?limit=1000&offset=1000"]);
    assert.equal(testid(body, "key-name"), "key-1000");
    assert.equal(testids(body, "key-name").length, 200);
    assert.match(testid(body, "keys-cut"), /^The first 200 are shown/);
  });

  test("a revoked key can leave the list, and the place of its answer stays", async () => {
    // That the browser then keeps the answer in it is React's part, as with the forms.
    const place = async () => {
      const { body } = await browser.get("/settings/keys");
      assert.equal(testids(body, "key-answers").length, 1);
      const row = body.indexOf('data-testid="key-name"');
      assert(row === -1 || body.indexOf('data-testid="key-answers"') < row, "above the list");
      return testids(body, "key-name");
    };
    data().keys = many(201, ({ id, index }) => apiKey({ id, name: `key-${index}` }));
    const { id } = data().keys[200];
    assert.equal((await place())[0], "key-200");
    assert.equal(JSON.parse((await send(revoke, { path: `/actions/keys/${id}` })).body).outcome, "done");
    const names = await place();
    assert.deepEqual([names.length, names.includes("key-200")], [200, false], "its row is gone");

    api.state.fail.data = () => ({ status: 500, body: {} });
    assert.deepEqual(await place(), [], "the list cannot be read");
    api.state.fail = { session: () => ({ status: 500, body: {} }) };
    await place();
  });
});

test("with the shared key one sentence stands there, nothing is asked, and no route exists", TIMEOUT, async () => {
  const api = await startFakeApi(makeHandler());
  const dashboard = await startDashboard({ BROWSERFLEET_DASHBOARD_API_URL: api.url, BROWSERFLEET_DASHBOARD_API_KEY: API_KEY });
  try {
    const { status, body } = await dashboard.get("/settings/keys");
    assert.equal(status, 200);
    assert.equal(testid(body, "keys-need-login"), NEED_LOGIN);
    assert.doesNotMatch(body, /data-testid="key-|data-action=/);
    assert.equal(testid((await dashboard.get("/settings")).body, "setting-keys"), NEED_LOGIN);
    for (const path of ["/actions/keys", `/actions/keys/${KEY_ID}`]) {
      const answer = await ask(dashboard.base, path, {
        method: "POST",
        headers: { Origin: dashboard.base, "Content-Type": "application/json", Cookie: `bf_session=${contract.routes.complete.ok.body.session_token}` },
        body: "{}",
      });
      assert.equal(answer.status, 404, path);
    }
    assert.equal(api.state.requests.some(({ path }) => path.includes("api-keys")), false);
    assert.deepEqual(api.state.violations, []);
  } finally {
    await dashboard.stop();
    await api.close();
  }
});
