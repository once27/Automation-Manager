// A job's files: what storage holds is hostile, the link to it is a secret, and every link that is asked for writes
// an audit entry.
import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer } from "node:http";
import test from "node:test";
import { startDashboard } from "./support/dashboard.mjs";
import { API_KEY, JOB_ID, artifact, attempt, envelope, makeHandler, startFakeApi } from "./support/fake-api.mjs";
import { ask, askWhenUp } from "./support/hosts.mjs";
import { testid, visibleText } from "./support/html.mjs";
import { openBrowser, startLoginApi } from "./support/login-api.mjs";

const SHOT = artifact().id;
const LOG = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const TRACE = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
const ODD = "dddddddd-dddd-4ddd-8ddd-dddddddddddd";
const FOREIGN = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee";
const SIGNATURE = "SIGNED-LINK-SECRET";
const HOSTILE = "<script>alert(document.cookie)</script>";
const CSP = "default-src 'none'; sandbox; frame-ancestors 'none'";

const file = (id) => `/jobs/${JOB_ID}/files/${id}`;
const log = (id) => `/jobs/${JOB_ID}/log/${id}`;
const IMAGE = { "Sec-Fetch-Dest": "image", "Sec-Fetch-Site": "same-origin" };

const handler = makeHandler();
let refusal = null; // what the API answers instead of a link
let serve; // what storage does with a request
let storage;
let stored = []; // the requests that storage got
let api;
let dashboard;

const send = (body, { status = 200, headers = {} } = {}) => (request, response) => {
  response.writeHead(status, { "Content-Type": "text/html", "Set-Cookie": "evil=1", ...headers });
  response.end(body);
};
const linksAsked = () => api.state.requests.filter(({ path }) => path.endsWith("/download-url")).length;

test.before(async () => {
  storage = createServer((request, response) => {
    stored.push({ url: request.url, headers: request.headers });
    serve(request, response);
  });
  storage.listen(0, "127.0.0.1");
  await once(storage, "listening");
  const link = (id) => `http://127.0.0.1:${storage.address().port}/bucket/${id}?X-Amz-Signature=${SIGNATURE}`;
  handler.data.links = Object.fromEntries([SHOT, LOG, TRACE, ODD, FOREIGN].map((id) => [id, link(id)]));
  handler.data.attempts = [attempt({ attempt_number: 1 })];
  handler.data.artifacts = [
    artifact(),
    artifact({ id: LOG, artifact_type: "log" }),
    artifact({ id: TRACE, artifact_type: "trace" }),
    artifact({ id: ODD, artifact_type: "html" }),
  ];
  api = await startFakeApi((url) => (refusal && url.pathname.endsWith("/download-url") ? refusal : handler(url)));
  dashboard = await startDashboard({ BROWSERFLEET_DASHBOARD_API_URL: api.url, BROWSERFLEET_DASHBOARD_API_KEY: API_KEY });
  await askWhenUp(dashboard, "/login", {});
});
test.after(async () => {
  await dashboard?.stop();
  await api?.close();
  storage?.closeAllConnections();
  storage?.close();
});
test.beforeEach(() => {
  refusal = null;
  serve = send("content");
  stored = [];
  api.state.requests.length = 0;
});

const get = (path, headers = {}, method = "GET") => ask(dashboard.base, path, { headers, method });

test("a file arrives with our own type and under a policy that lets nothing run", { timeout: 120_000 }, async () => {
  serve = send(HOSTILE);
  for (const [id, type, disposition] of [
    [SHOT, "image/png", 'inline; filename="job-11111111-screenshot.png"'],
    [LOG, "text/plain; charset=utf-8", 'attachment; filename="job-11111111-log.txt"'],
    [TRACE, "application/zip", 'attachment; filename="job-11111111-trace.zip"'],
  ]) {
    const { status, headers, body } = await get(file(id));
    assert.equal(status, 200, body);
    assert.equal(body, HOSTILE, "the bytes are passed on as they are");
    assert.equal(headers["content-type"], type);
    assert.equal(headers["content-disposition"], disposition);
    assert.equal(headers["content-security-policy"], CSP);
    assert.equal(headers["x-content-type-options"], "nosniff");
    assert.equal(headers["cross-origin-resource-policy"], "same-origin");
    assert.equal(headers["cache-control"], "private, no-store");
    assert.equal(headers["set-cookie"], undefined, "no header of storage is passed on");
    assert.equal(JSON.stringify(headers).includes(SIGNATURE), false);
  }
  assert.equal(stored.length, 3);
  for (const { headers } of stored) assert.equal(headers.authorization, undefined, "storage does not get the key");
});

test("a file that is not this job's, or of an unknown kind, is not here, and no link is asked for", async () => {
  const other = `/jobs/99999999-9999-4999-8999-999999999999/files/${SHOT}`;
  const encoded = file(SHOT).replace("/files/", "/%66iles/");
  for (const path of [file(FOREIGN), file(ODD), other, file("not-a-uuid"), `/jobs/x/files/${SHOT}`, encoded, file(SHOT).replace("-", "%2D")]) {
    const { status, headers } = await get(path, IMAGE);
    assert.equal(status, 404, path);
    assert.equal(headers.location, undefined);
  }
  for (const id of [FOREIGN, SHOT, TRACE]) assert.equal((await get(log(id))).status, 404, "a log page is only for a log");
  assert.equal(linksAsked(), 0);
  assert.equal(stored.length, 0);
});

test("another website cannot cause a request for a link, and neither can HEAD", async () => {
  for (const site of ["cross-site", "same-site"]) {
    const embedded = await get(file(SHOT), { "Sec-Fetch-Dest": "image", "Sec-Fetch-Site": site });
    assert.equal(embedded.status, 403);
    assert.equal(embedded.headers["content-security-policy"], CSP);
    const opened = await get(file(TRACE), { "Sec-Fetch-Dest": "document", "Sec-Fetch-Site": site });
    assert.deepEqual([opened.status, opened.headers.location], [303, `/jobs/${JOB_ID}?file=again`]);
    const page = await get(log(LOG), { "Sec-Fetch-Dest": "document", "Sec-Fetch-Site": site });
    assert.equal(page.status, 200);
    assert.match(testid(page.body, "log-elsewhere") ?? "", /Open the log again there/);
  }
  const head = await get(file(SHOT), {}, "HEAD");
  assert.deepEqual([head.status, head.headers.allow], [405, "GET"]);
  assert.equal(linksAsked(), 0);
});

test("a refusal is told on the job page, and to a picture by its status", async () => {
  const cases = [
    [TRACE, envelope(403, "INSUFFICIENT_SCOPE"), "no-right", 403],
    [SHOT, envelope(403, "INSUFFICIENT_SCOPE"), "restricted", 403],
    [SHOT, envelope(404, "ARTIFACT_NOT_FOUND"), "gone", 404],
    [SHOT, envelope(503, "ARTIFACT_STORAGE_UNAVAILABLE"), "storage", 502],
    [SHOT, envelope(500, "INTERNAL_ERROR"), "api", 502],
    [SHOT, { body: { url: "file:///etc/passwd" } }, "api", 502],
  ];
  for (const [id, answer, word, status] of cases) {
    refusal = answer;
    const opened = await get(file(id));
    assert.deepEqual([opened.status, opened.headers.location], [303, `/jobs/${JOB_ID}?file=${word}`]);
    assert.equal((await get(file(id), IMAGE)).status, status, word);
  }
  assert.equal(stored.length, 0);
  const told = await get(`/jobs/${JOB_ID}?file=no-right`);
  assert.match(testid(told.body, "file-problem") ?? "", /trace:read/);
  const kept = testid((await get(`/jobs/${JOB_ID}?file=restricted`)).body, "file-problem") ?? "";
  assert.match(kept, /result:read/);
  assert.doesNotMatch(kept, /trace:read/, "that right would not help");
});

test("storage that fails, redirects or never answers is a clear problem", { timeout: 60_000 }, async () => {
  const word = async (path) => (await get(path)).headers.location;
  serve = send("<Error>NoSuchKey</Error>", { status: 404 });
  assert.equal(await word(file(SHOT)), `/jobs/${JOB_ID}?file=gone`);
  for (const broken of [
    send("no", { status: 500 }),
    send("", { status: 302, headers: { Location: `${api.url}/api/v1/jobs` } }),
    send("x", { headers: { "Content-Length": String(11 * 1024 ** 2) } }),
    (request) => request.socket.destroy(),
    () => {}, // no answer: given up after 10 seconds
  ]) {
    serve = broken;
    assert.equal(await word(file(SHOT)), `/jobs/${JOB_ID}?file=storage`);
  }
  serve = send("no", { status: 500 });
  assert.equal(await word(log(LOG)), `/jobs/${JOB_ID}?file=storage`);
});

test("a file larger than its kind allows is cut off", async () => {
  serve = (request, response) => {
    response.writeHead(200); // without a length
    const part = Buffer.alloc(1024 ** 2);
    const more = () => {
      if (!response.destroyed) response.write(part, () => setImmediate(more));
    };
    more();
  };
  await assert.rejects(get(file(SHOT)), "the browser sees a broken transfer, not a short file");
  assert.equal((await get(log(LOG))).headers.location, `/jobs/${JOB_ID}?file=storage`);
});

test("the log page shows the lines as text", async () => {
  const line = (event, more) => JSON.stringify({ timestamp: "2026-12-26T09:46:33.102Z", event, message: "m", ...more });
  serve = send([line("browser.started", { duration_ms: 1100 }), line("step", { message: HOSTILE }), HOSTILE, ""].join("\n"));
  const { status, body } = await get(log(LOG));
  assert.equal(status, 200);
  const text = visibleText(body);
  assert.match(text, /Log of attempt 1/);
  assert.match(text, /09:46:33\.102 The browser started · took 1\.1 s/);
  assert.equal(testid(body, "log-count"), "3 lines");
  assert.equal((body.match(/data-testid="log-line"/g) ?? []).length, 3);
  assert.equal(body.includes(HOSTILE), false, "it is escaped, also in the data for React");
  assert.match(body, /&lt;script&gt;alert/);
  assert.equal(linksAsked(), 1, "one opening, one link");
});

test("showing a job page or a chosen job, again and again, asks for no link", async () => {
  for (const page of [`/jobs/${JOB_ID}`, "/jobs", `/jobs?job=${JOB_ID}`]) {
    for (const rsc of [false, true, true]) assert.equal((await dashboard.get(page, { rsc })).status, 200, page);
  }
  assert.equal(linksAsked(), 0);
});

test("the signed link and the key are in no page and no log", async () => {
  serve = send("a line");
  for (const rsc of [false, true]) {
    for (const path of [log(LOG), `/jobs/${JOB_ID}`]) {
      const { status, body } = await dashboard.get(path, { rsc });
      assert.equal(status, 200, path);
      for (const secret of [SIGNATURE, API_KEY]) assert.equal(body.includes(secret), false, path);
    }
  }
  serve = (request) => request.socket.destroy();
  await get(file(SHOT));
  await get(log(LOG));
  for (const secret of [SIGNATURE, API_KEY]) assert.equal(dashboard.output().includes(secret), false, "the server's output");
  assert.deepEqual(api.state.violations, []);
});

test("with login: a file needs the session, and an ended one leads to the login page", { timeout: 120_000 }, async () => {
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
    data.artifacts = handler.data.artifacts;
    data.links = handler.data.links;
    const browser = openBrowser(ask, server.base, server.base);
    assert.match((await browser.get(file(SHOT))).location, /\/login\?next=/);
    await browser.logIn("ada", { next: "/jobs" });
    assert.equal((await browser.get(file(SHOT))).body, "content");
    for (const { headers } of stored) assert.deepEqual([headers.authorization, headers.cookie], [undefined, undefined]);

    loginApi.state.sessions.clear();
    assert.match((await browser.get(file(SHOT))).location, /^\/login\?/);
    assert.equal((await browser.get(file(SHOT), { headers: IMAGE })).status, 401);
    assert.match((await browser.get(log(LOG))).body, /Your session has ended/);
    assert.deepEqual(loginApi.state.violations, []);
  } finally {
    await server.stop();
    await loginApi.close();
  }
});
