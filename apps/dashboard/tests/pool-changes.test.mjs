// Making and changing pools and moving workers: the rules and words from the sources, and the dashboard's own routes
// against an API that follows login-contract.json. What the forms do in a browser (typed text under a refresh, focus)
// needs a browser: here only that their place on the page and what they start from stay the same.
import assert from "node:assert/strict";
import { after, before, beforeEach, describe, test } from "node:test";
import { NOT_KNOWN, createFormSender } from "../app/lib/actions.ts";
import {
  CHANGED_MEANWHILE,
  CHANGED_UNREADABLE,
  NAME_TAKEN,
  NEW_POOL,
  POOL_LOST,
  keepTyped,
  moveTold,
  movedMeanwhile,
  parseMove,
  parseNewPool,
  parsePoolEdit,
  poolText,
  readNewPool,
  readPoolEdit,
  storedPool,
} from "../app/lib/pool-form.ts";
import { startDashboard } from "./support/dashboard.mjs";
import { API_KEY, MISSING_ID, POOL_ID, WORKER_ID, makeHandler, pool, poolEtag, startFakeApi, worker } from "./support/fake-api.mjs";
import { ask, askWhenUp } from "./support/hosts.mjs";
import { testid, testids, visibleText } from "./support/html.mjs";
import { contract, openBrowser, startLoginApi } from "./support/login-api.mjs";

const TIMEOUT = { timeout: 180_000 };
const OTHER_POOL = "abcdefab-7777-4777-8777-777777777778";
const POOL_PATH = `/api/v1/worker-pools/${POOL_ID}`;
const ETAG = `"${"a".repeat(32)}"`;
const opened = storedPool(pool(), ETAG);
const typed = (changes) => ({ ...poolText(opened), ...changes });
const wrongOf = (changes) => readNewPool({ ...NEW_POOL, name: "p", limit: "1", ...changes }).wrong;

test("a pool is offered for a change only when all of it and its version can be read", () => {
  assert.deepEqual(opened, { name: "pool-one", description: "General work", labels: { tier: "standard" }, max_concurrency: 4, etag: ETAG });
  for (const etag of [undefined, null, "", "a".repeat(32), `W/${ETAG}`, `"${"A".repeat(32)}"`, `${ETAG}\r\nX: 1`, `${ETAG}\n`, '"*"']) {
    assert.equal(storedPool(pool(), etag), null, String(etag));
  }
  for (const odd of [{ name: null }, { labels: { a: 1 } }, { labels: [] }, { max_concurrency: null }, { max_concurrency: 0 }, { description: 1 }]) {
    assert.equal(storedPool(pool(odd), ETAG), null, JSON.stringify(odd));
  }
});

test("the form is read into what the API takes", () => {
  const read = readNewPool({ name: "  gpu ", description: " Two\nlines ", labels: "tier=fast\n\n site = a=b \n__proto__=x\n", limit: " 12 " });
  assert.deepEqual([read.fields.name, read.fields.description, read.fields.max_concurrency], ["gpu", "Two\nlines", 12]);
  assert.equal(JSON.stringify(read.fields.labels), '{"tier":"fast","site":"a=b","__proto__":"x"}');
  assert.equal(readNewPool({ ...NEW_POOL, name: "p", limit: "1" }).fields.description, null);
});

test("what cannot be right is told in plain words before anything is sent", () => {
  assert.equal(readNewPool(NEW_POOL).wrong.length, 2, "a name and a limit are needed");
  assert.match(wrongOf({ name: "x".repeat(121) })[0], /at most 120 characters/);
  assert.equal(wrongOf({ name: "\u{1f600}".repeat(120) }), undefined, "an emoji is one character, as in the API");
  for (const name of ["a\tb", "a\u00a0b", "a\u200bb", "a\u202eb"]) assert.match(wrongOf({ name })[0], /cannot be seen/, JSON.stringify(name));
  assert.match(wrongOf({ description: "x".repeat(1001) })[0], /at most 1000/);
  for (const description of ["a\u0007b", "a\u202eb"]) assert.match(wrongOf({ description })[0], /cannot be seen/);
  for (const labels of ["tier", "=fast", "tier=", "a=b\ntier"]) assert.match(wrongOf({ labels })[0], /^Line \d of the labels must be a name/, labels);
  assert.match(wrongOf({ labels: "a=1\na=2" })[0], /^Line 2 .* there already/);
  assert.match(wrongOf({ labels: Array.from({ length: 51 }, (_, index) => `k${index}=v`).join("\n") })[0], /at most 50 labels/);
  assert.match(wrongOf({ labels: `a=${"x".repeat(101)}` })[0], /too long/);
  for (const limit of ["", "0", "-1", "1.5", "1e3", "2147483648", "ten"]) assert.match(wrongOf({ limit })[0], /whole number from 1/, limit);
  const large = Array.from({ length: 50 }, (_, index) => `k${index}=${"\u4e00".repeat(100)}`).join("\n");
  assert.match(wrongOf({ labels: large, description: "\u4e00".repeat(1000) })[0], /too long for the dashboard/);
});

test("only what the person changed is sent", () => {
  assert.deepEqual(readPoolEdit(typed({ limit: "2" }), opened), { edit: { max_concurrency: 2 } });
  assert.deepEqual(readPoolEdit(typed({ description: " ", labels: "" }), opened), { edit: { description: null, labels: {} } });
  for (const same of [{}, { limit: " 4" }, { labels: " tier = standard " }]) {
    assert.match(readPoolEdit(typed(same), opened).wrong[0], /^Nothing here is different/, JSON.stringify(same));
  }
  assert.equal(readPoolEdit(typed({ limit: "x", labels: "y" }), opened).wrong.length, 2);
  const ordered = storedPool(pool({ labels: { b: "2", a: "1" } }), ETAG);
  assert.match(readPoolEdit({ ...poolText(ordered), labels: "a=1\nb=2" }, ordered).wrong[0], /^Nothing here is different/);
});

test("after somebody else's change the typed text stays, and the rest is as it is stored now", () => {
  const stored = storedPool(pool({ description: "Theirs", max_concurrency: 9 }), `"${"b".repeat(32)}"`);
  const text = keepTyped(typed({ limit: "2" }), opened, stored);
  assert.deepEqual(text, { name: "pool-one", description: "Theirs", labels: "tier=standard", limit: "2" });
  assert.deepEqual(readPoolEdit(text, stored), { edit: { max_concurrency: 2 } });
});

test("only known fields in their form are taken from a browser", () => {
  const fields = { name: "p", description: null, labels: {}, max_concurrency: 1 };
  assert.deepEqual(parseNewPool(fields), fields);
  for (const wrong of [null, [], {}, { ...fields, more: 1 }, { ...fields, name: 1 }, { ...fields, labels: { a: 1 } }, { ...fields, max_concurrency: "1" }]) {
    assert.equal(parseNewPool(wrong), undefined, JSON.stringify(wrong));
  }
  const change = { etag: ETAG, edit: { max_concurrency: 2 } };
  assert.deepEqual(parsePoolEdit(change), change);
  for (const etag of ["*", `W/${ETAG}`, `${ETAG}, "x"`, `${ETAG}\r\nX: 1`, "", null, ["a"]]) {
    assert.equal(parsePoolEdit({ ...change, etag }), undefined, JSON.stringify(etag));
  }
  for (const edit of [{}, null, { name: "new" }, { labels: null }, { max_concurrency: null }, { tenant_id: "x" }]) {
    assert.equal(parsePoolEdit({ ...change, edit }), undefined, JSON.stringify(edit));
  }
  assert.deepEqual(parseMove({ worker: WORKER_ID, from: null }), { worker: WORKER_ID, from: null });
  for (const wrong of [{ worker: WORKER_ID }, { worker: "../jobs", from: null }, { worker: WORKER_ID, from: "x" }, { worker: WORKER_ID, from: null, to: null }]) {
    assert.equal(parseMove(wrong), undefined, JSON.stringify(wrong));
  }
});

test("a move says which way it goes, and that jobs go on", () => {
  const from = (id, fromName = null) => moveTold({ id: WORKER_ID, name: "w", from: id, fromName }, POOL_ID).join(" ");
  assert.match(from(POOL_ID.toUpperCase()), /then in no pool.*jobs it has now go on/);
  assert.match(from(null), /in no pool now.*can then get jobs.*go on/);
  assert.match(from(OTHER_POOL, "gpu"), /leaves the pool gpu/);
  assert.equal(movedMeanwhile(POOL_ID, POOL_ID.toUpperCase()), null);
  assert.match(movedMeanwhile(POOL_ID, null), /was in no pool\. Nothing was changed/);
  assert.match(movedMeanwhile(null, POOL_ID), /was in another pool\. Nothing was changed/);
});

test("two clicks on a form send one request, and an answer that is not ours is not known", async () => {
  const sent = [];
  let finish;
  const send = createFormSender((path, init) => {
    sent.push([path, init.method, init.body]);
    return new Promise((resolve) => (finish = resolve));
  });
  const first = send({ path: "/actions/pools", body: { name: "p" } });
  assert.equal(send({ path: "/actions/pools", body: { name: "p" } }), null);
  const raw = { outcome: "done", message: "ok", id: POOL_ID };
  finish({ json: async () => raw });
  assert.deepEqual(await first, { answer: { outcome: "done", message: "ok" }, raw });
  assert.deepEqual(sent, [["/actions/pools", "POST", '{"name":"p"}']]);
  assert.notEqual(send({ path: "/x", body: {} }), null, "after the answer another one can go");
  assert.deepEqual(await createFormSender(async () => ({ json: async () => ({ secret: "x" }) }))({ path: "/x", body: {} }), { answer: NOT_KNOWN });
});

describe("the pages and routes, with login", TIMEOUT, () => {
  let api;
  let dashboard;
  let browser;
  const data = () => api.state.tenants.acme.handler.data;
  const send = (path, body, { headers, ...options } = {}) =>
    browser.post(path, {
      dest: "empty",
      body: typeof body === "string" ? body : JSON.stringify(body),
      headers: { "Content-Type": "application/json", "Sec-Fetch-Site": "same-origin", ...headers },
      ...options,
    });
  const EDIT = `/actions/pools/${POOL_ID}`;
  const MOVE = `${EDIT}/workers`;
  const change = (edit, etag = poolEtag(data().pools[0])) => ({ etag, edit });
  const fresh = { name: "gpu", description: null, labels: { tier: "fast" }, max_concurrency: 3 };
  const changes = () => api.state.requests.filter(({ method }) => method !== "GET");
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
    api.state.fail = {};
    api.state.violations = [];
    for (const { handler } of Object.values(api.state.tenants)) Object.assign(handler.data, { pools: [pool()], workers: [worker()] });
    await open("cleo");
  });
  after(async () => {
    await dashboard?.stop();
    await api?.close();
  });

  test("an administrator gets the forms, an operator and a viewer one line instead", async () => {
    let { body } = await browser.get("/pools");
    assert.match(body, /href="\/pools\/new"/);
    ({ body } = await browser.get(`/pools/${POOL_ID}`));
    assert.match(body, /data-action="change-pool"/);
    assert.match(body, /data-testid="worker-move"/);
    assert.equal(testid(body, "look-only"), undefined);
    ({ body } = await browser.get("/pools/new"));
    assert.match(body, /data-testid="pool-form"/);
    assert.match(visibleText(body), /cannot be changed later, and a pool cannot be deleted/);
    assert.match(visibleText(body), /Lowering it stops nothing/);
    assert.doesNotMatch(/<main[\s\S]*<\/main>/.exec(body)[0], /<(?:input|textarea|select)[^>]* name=/, "nothing typed can get into an address");

    for (const [person, role] of [["ada", "operator"], ["bob", "viewer"]]) {
      await open(person);
      assert.doesNotMatch((await browser.get("/pools")).body, /href="\/pools\/new"/, person);
      for (const page of [`/pools/${POOL_ID}`, "/pools/new"]) {
        ({ body } = await browser.get(page));
        assert.doesNotMatch(body, /data-action=|data-testid="(?:pool-form|worker-move)"/, `${person} ${page}`);
        assert.equal(testid(body, "look-only"), `Your role (${role}) can look, not change.`);
      }
    }
  });

  test("without a pool, only an administrator is told to make one here", async () => {
    for (const [person, said] of [["cleo", /^Make the first one with “New pool”/], ["ada", /^An administrator can make one here\.$/]]) {
      await open(person);
      data().pools = [];
      const { body } = await browser.get("/pools");
      assert.match(testid(body, "first-pool"), said, person);
      assert.equal(/href="\/pools\/new"/.test(body), person === "cleo", person);
    }
  });

  test("the forms keep their place, and their key, when nothing can be read", async () => {
    // The browser keeps what is typed as long as the element, its key and its place are the same. That is React's part.
    const forms = async () => {
      const { body } = await browser.get(`/pools/${POOL_ID}`, { dest: "empty", headers: { RSC: "1" } });
      return [...body.matchAll(/\["\$","\$L[0-9a-f]+","([0-9a-f-]{36})",\{"(id|pool)":/g)].map(([, key, first]) => `${first} ${key}`).sort();
    };
    const good = await forms();
    assert.deepEqual(good, [`id ${POOL_ID}`, `pool ${POOL_ID}`]);
    api.state.fail.data = () => ({ status: 500, body: {} });
    assert.deepEqual(await forms(), good);
    api.state.fail = { session: () => ({ status: 500, body: {} }) };
    assert.deepEqual(await forms(), good);
    api.state.fail = {};
    api.state.sessions.clear();
    assert.deepEqual(await forms(), good);
  });

  test("a pool without a version is shown, and not offered for a change", async () => {
    api.state.fail.data = (url) => (url.pathname === POOL_PATH ? { body: pool() } : undefined);
    const { body } = await browser.get(`/pools/${POOL_ID}`);
    assert.doesNotMatch(body, /data-action="change-pool"/);
    assert.match(testid(body, "pool-fixed"), /cannot be changed safely from here/);
  });

  test("the page of a pool lists its workers only, and one that is not there is not found", async () => {
    data().workers = [worker({ name: "inside", pool_id: POOL_ID.toUpperCase() }), worker({ id: MISSING_ID, name: "outside" })];
    const { body } = await browser.get(`/pools/${POOL_ID}`);
    assert.deepEqual(testids(body, "worker-name"), ["inside"]);
    assert.match(body, /<optgroup label="In this pool"><option[^>]*>inside/);
    assert.match(body, /<optgroup label="In no pool"><option[^>]*>outside/);
    data().workers = [];
    assert.match(testid((await browser.get(`/pools/${POOL_ID}`)).body, "pool-empty"), /jobs that ask for it wait/);
    for (const page of [`/pools/${MISSING_ID}`, "/pools/not-a-uuid"]) assert.match(visibleText((await browser.get(page)).body), /Not found/, page);
  });

  test("a new pool is made once, with the person's session, and leads to its page", async () => {
    const session = browser.jar.get("bf_session").value;
    const { status, body, headers } = await send("/actions/pools", fresh);
    assert.equal(status, 200, body);
    assert.equal(headers["cache-control"], "no-store");
    const answer = JSON.parse(body);
    assert.deepEqual([answer.outcome, answer.id], ["done", data().pools[1].id]);
    assert.deepEqual(
      changes().map(({ method, path, authorization, body: sent }) => [method, path, authorization, JSON.parse(sent)]),
      [["POST", "/api/v1/worker-pools", `Bearer ${session}`, fresh]],
    );
    const again = await send("/actions/pools", fresh);
    assert.deepEqual([again.status, JSON.parse(again.body)], [409, { outcome: "changed", message: NAME_TAKEN }]);
    assert.equal(data().pools.length, 2);
    assert.deepEqual(api.state.violations, []);
    assert.equal(dashboard.output().includes(session), false);
  });

  test("a change is a PATCH with only the changed fields and the version that was seen", async () => {
    const etag = poolEtag(data().pools[0]);
    const { status, body } = await send(EDIT, change({ max_concurrency: 1 }));
    assert.deepEqual([status, JSON.parse(body).outcome], [200, "done"]);
    assert.deepEqual(changes().map((sent) => [sent.method, sent.path, sent.ifMatch, sent.body]), [["PATCH", POOL_PATH, etag, '{"max_concurrency":1}']]);
    assert.deepEqual([data().pools[0].max_concurrency, data().pools[0].description], [1, "General work"]);
    assert.deepEqual(api.state.violations, []);
  });

  test("somebody else's change is not overwritten, and what is stored now comes back", async () => {
    const seen = change({ max_concurrency: 1 });
    Object.assign(data().pools[0], { description: "Theirs", max_concurrency: 9 });
    const { status, body } = await send(EDIT, seen);
    assert.equal(status, 409);
    const { stored, ...answer } = JSON.parse(body);
    assert.deepEqual(answer, { outcome: "changed", message: CHANGED_MEANWHILE });
    assert.deepEqual(stored, { name: "pool-one", description: "Theirs", labels: { tier: "standard" }, max_concurrency: 9, etag: poolEtag(data().pools[0]) });
    assert.equal(changes().length, 1, "never sent again by itself");
    assert.equal(data().pools[0].max_concurrency, 9);

    assert.equal((await send(EDIT, { ...seen, etag: stored.etag })).status, 200, "the person decided");
    assert.deepEqual([data().pools[0].description, data().pools[0].max_concurrency], ["Theirs", 1]);

    api.state.fail.data = () => ({ status: 500, body: {} });
    assert.deepEqual(JSON.parse((await send(EDIT, seen)).body), { outcome: "changed", message: CHANGED_UNREADABLE });
  });

  test("a worker is put into the pool and taken out, only from where it was seen", async () => {
    const at = `/api/v1/workers/${WORKER_ID}/pool`;
    let answer = await send(MOVE, { worker: WORKER_ID, from: null });
    assert.deepEqual([answer.status, JSON.parse(answer.body).message], [200, "Done: you put the worker into this pool."]);
    answer = await send(MOVE, { worker: WORKER_ID, from: POOL_ID });
    assert.deepEqual([answer.status, JSON.parse(answer.body).message], [200, "Done: you took the worker out of this pool."]);
    assert.deepEqual(changes().map(({ method, path, body }) => [method, path, body]), [["PUT", at, `{"pool_id":"${POOL_ID}"}`], ["PUT", at, '{"pool_id":null}']]);

    data().workers[0].pool_id = OTHER_POOL;
    answer = await send(MOVE, { worker: WORKER_ID, from: POOL_ID });
    assert.equal(answer.status, 409);
    assert.match(JSON.parse(answer.body).message, /was in another pool\. Nothing was changed/);
    assert.equal(data().workers[0].pool_id, OTHER_POOL, "it is not taken out of a pool that somebody else chose");
    assert.match(JSON.parse((await send(MOVE, { worker: MISSING_ID, from: null })).body).message, /not known here any more/);
    assert.equal(changes().length, 2);
    assert.deepEqual(api.state.violations, []);
  });

  test("a hand-made request without the right is refused by the API, and an older API has its own words", async () => {
    await open("ada");
    for (const [path, body] of [["/actions/pools", fresh], [EDIT, change({ max_concurrency: 1 })], [MOVE, { worker: WORKER_ID, from: null }]]) {
      const answer = await send(path, body);
      assert.deepEqual([answer.status, JSON.parse(answer.body).message], [403, "Your role does not allow this. Nothing was changed."], path);
      api.state.fail.change = () => ({ status: 403, body: { error: { code: "API_KEY_REQUIRED", message: "API-MESSAGE-NOT-SHOWN" } } });
      assert.match(JSON.parse((await send(path, body)).body).message, /^This BrowserFleet API does not let people do this yet, only API keys\./, path);
      api.state.fail = {};
    }
    assert.deepEqual([data().pools, data().workers[0].pool_id], [[pool()], null]);
  });

  test("another website cannot cause a change, and what is no change is refused before the API is asked", async () => {
    for (const [path, body] of [["/actions/pools", fresh], [EDIT, change({ max_concurrency: 1 })], [MOVE, { worker: WORKER_ID, from: null }]]) {
      for (const from of ["https://evil.example", null, "null"]) assert.equal((await send(path, body, { from })).status, 403, `${path} ${from}`);
      assert.equal((await send(path, body, { headers: { "Sec-Fetch-Site": "cross-site" } })).status, 403, path);
      assert.equal((await send(path, body, { headers: { "Content-Type": "text/plain" } })).status, 415, path);
      assert.equal((await browser.get(path)).status, 405, path);
      for (const wrong of ["", "[]", { ...body, more: 1 }]) assert.equal((await send(path, wrong)).status, 400, path);
    }
    for (const etag of ["*", 'W/"x"', '"x", "y"', `${ETAG}\r\nX-Other: 1`]) {
      assert.equal((await send(EDIT, change({ max_concurrency: 1 }, etag))).status, 400, etag);
    }
    assert.equal((await send("/actions/pools/..%2Fworkers", change({ max_concurrency: 1 }))).status, 400);
    assert.equal(api.state.requests.length, 0);
  });

  test("an ended session leads back to the page, and a lost answer is not called a failure", async () => {
    api.state.fail.change = () => ({ status: 503, body: {} });
    assert.deepEqual(JSON.parse((await send("/actions/pools", fresh)).body), POOL_LOST);
    assert.deepEqual(JSON.parse((await send(EDIT, change({ max_concurrency: 1 }))).body), NOT_KNOWN);
    assert.equal(changes().length, 2, "never repeated by itself");
    // The lost one may have been stored, so the next answer must not say that it was somebody else.
    for (const words of [CHANGED_MEANWHILE, CHANGED_UNREADABLE]) assert.match(words, /by somebody else or by an earlier save of yours\. This save was not stored/);
    api.state.fail.change = () => ({ status: 422, body: { error: { message: "API-MESSAGE-NOT-SHOWN" } } });
    assert.equal(JSON.parse((await send("/actions/pools", fresh)).body).message, "The API did not accept what was typed. Nothing was changed.");
    api.state.fail = {};
    api.state.sessions.clear();
    for (const [path, body, next] of [["/actions/pools", fresh, "/pools/new"], [EDIT, change({ max_concurrency: 1 }), `/pools/${POOL_ID}`]]) {
      const answer = await send(path, body);
      assert.equal(answer.status, 401);
      assert.equal(JSON.parse(answer.body).login, `/login?next=${encodeURIComponent(next)}`);
    }
    assert.deepEqual(data().pools, [pool()]);
  });
});

test("with the shared key a pool can be read, and there is no form and no route", TIMEOUT, async () => {
  const api = await startFakeApi(makeHandler());
  const dashboard = await startDashboard({ BROWSERFLEET_DASHBOARD_API_URL: api.url, BROWSERFLEET_DASHBOARD_API_KEY: API_KEY });
  try {
    const { status, body } = await dashboard.get(`/pools/${POOL_ID}`);
    assert.equal(status, 200);
    assert.equal(testid(body, "pool-description"), "General work");
    assert.doesNotMatch(body, /data-action=|can look, not change|data-testid="(?:pool-form|worker-move|pool-fixed)"/);
    assert.equal((await dashboard.get("/pools/new")).status, 404);
    api.state.requests.length = 0;
    for (const path of ["/actions/pools", `/actions/pools/${POOL_ID}`, `/actions/pools/${POOL_ID}/workers`]) {
      const answer = await ask(dashboard.base, path, {
        method: "POST",
        headers: { Origin: dashboard.base, "Content-Type": "application/json", Cookie: `bf_session=${contract.routes.complete.ok.body.session_token}` },
        body: "{}",
      });
      assert.equal(answer.status, 404, path);
    }
    assert.equal(api.state.requests.length, 0);
    assert.deepEqual(api.state.violations, []);
  } finally {
    await dashboard.stop();
    await api.close();
  }
});
