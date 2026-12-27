import assert from "node:assert/strict";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";
import { createServer } from "node:http";
import { once } from "node:events";
import {
  API_KEY,
  JOB_ID,
  NO_ANSWER,
  POOL_ID,
  SECRET_INPUT,
  SECRET_RESULT,
  WORKER_ID,
  artifact,
  defaultHandler,
  envelope,
  jobDetail,
  makeHandler,
  startFakeApi,
} from "./support/fake-api.mjs";
import { appDirectory, startDashboard } from "./support/dashboard.mjs";
import { h1Count, testid, titleOf } from "./support/html.mjs";

const PAGES = ["/", "/jobs", "/workers", "/pools", `/pools/${POOL_ID}`, "/workflows", "/settings"];
const WORKFLOW_PAGE = "/workflows/33333333-3333-4333-8333-333333333333";

test("missing key shows a setup message naming the variable and sends no request", { timeout: 90_000 }, async () => {
  const api = await startFakeApi(defaultHandler);
  const dashboard = await startDashboard({ BROWSERFLEET_DASHBOARD_API_URL: api.url });
  try {
    for (const page of PAGES) {
      const { status, body } = await dashboard.get(page);
      assert.equal(status, 200);
      assert.equal(testid(body, "problem-kind"), "config", page);
      assert.match(body, /BROWSERFLEET_DASHBOARD_API_KEY/);
      assert.match(body, /href="\/workers"/, "the navigation still renders");
      assert.equal(h1Count(body), 1, `${page} keeps one h1 on a problem panel`);
    }
    assert.equal(api.state.requests.length, 0);
  } finally {
    await dashboard.stop();
    await api.close();
  }
});

test("an unknown route gives a not-found page with a heading, a title and the navigation", { timeout: 90_000 }, async () => {
  const dashboard = await startDashboard({});
  try {
    const { status, body } = await dashboard.get("/no-such-page");
    assert.equal(status, 404);
    assert.equal(h1Count(body), 1);
    assert.equal(titleOf(body), "Not found | BrowserFleet");
    assert.match(body, /href="\/workers"/);
  } finally {
    await dashboard.stop();
  }
});

test("an unreachable API shows a clear message, not a stack trace", { timeout: 90_000 }, async () => {
  const api = await startFakeApi(defaultHandler);
  const deadUrl = api.url;
  await api.close();
  const dashboard = await startDashboard({
    BROWSERFLEET_DASHBOARD_API_URL: deadUrl,
    BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
  });
  try {
    const { status, body } = await dashboard.get("/workers");
    assert.equal(status, 200);
    assert.equal(testid(body, "problem-kind"), "unreachable");
    assert(body.includes(deadUrl));
    assert.doesNotMatch(body, /ECONNREFUSED|\n\s+at /);
  } finally {
    await dashboard.stop();
  }
});

test("an API URL with credentials is rejected without echoing them", { timeout: 90_000 }, async () => {
  const api = await startFakeApi(defaultHandler);
  const password = "PASSWORD-SENTINEL-9f3";
  const userinfoUrl = api.url.replace("http://", `http://dashuser:${password}@`);
  const dashboard = await startDashboard({
    BROWSERFLEET_DASHBOARD_API_URL: userinfoUrl,
    BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
  });
  try {
    for (const page of PAGES) {
      for (const rsc of [false, true]) {
        const { status, body } = await dashboard.get(page, { rsc });
        assert.equal(status, 200);
        assert.equal(body.includes(password), false, `${page} rsc=${rsc} leaks the password`);
        assert.equal(body.includes("dashuser"), false, `${page} rsc=${rsc} leaks the user name`);
        if (!rsc) {
          assert.equal(testid(body, "problem-kind"), "config", page);
          assert.match(body, /must not contain credentials/);
        }
      }
    }
    assert.equal(api.state.requests.length, 0, "no request is sent with a credentialed URL");
  } finally {
    await dashboard.stop();
    await api.close();
  }
});

test("an uppercase URL scheme is accepted", { timeout: 90_000 }, async () => {
  const api = await startFakeApi(defaultHandler);
  const dashboard = await startDashboard({
    BROWSERFLEET_DASHBOARD_API_URL: api.url.replace("http://", "HTTP://"),
    BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
  });
  try {
    const { status, body } = await dashboard.get("/workers");
    assert.equal(status, 200);
    assert.notEqual(testid(body, "problem-kind"), "config", "HTTP:// is a valid scheme");
    assert(api.state.requests.length > 0, "the API was called");
  } finally {
    await dashboard.stop();
    await api.close();
  }
});

for (const [label, suffix] of [
  ["a query string", "?token=QUERY-SENTINEL-1c7"],
  ["a fragment", "#FRAGMENT-SENTINEL-1c7"],
  ["an empty query marker", "?"],
]) {
  test(`an API URL with ${label} is a config problem, is not echoed and sends no request`, { timeout: 90_000 }, async () => {
    const api = await startFakeApi(defaultHandler);
    const dashboard = await startDashboard({
      BROWSERFLEET_DASHBOARD_API_URL: `${api.url}${suffix}`,
      BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
    });
    try {
      for (const rsc of [false, true]) {
        const { status, body } = await dashboard.get("/workers", { rsc });
        assert.equal(status, 200);
        assert.equal(body.includes("SENTINEL"), false, `rsc=${rsc} echoes the value`);
        if (!rsc) assert.equal(testid(body, "problem-kind"), "config");
      }
      assert.equal(api.state.requests.length, 0, "no request is sent");
    } finally {
      await dashboard.stop();
      await api.close();
    }
  });
}

test("plain http to another machine is a config problem, is not echoed and sends no request", { timeout: 90_000 }, async () => {
  const api = await startFakeApi(defaultHandler);
  // Not a loopback address by the rule, yet it reaches the fake API, so a request that was sent would be seen.
  const elsewhere = api.url.replace("127.0.0.1", "[::ffff:127.0.0.1]");
  const dashboard = await startDashboard({
    BROWSERFLEET_DASHBOARD_API_URL: `${elsewhere}/PATH-SENTINEL-5b2`,
    BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
  });
  try {
    for (const page of PAGES) {
      for (const rsc of [false, true]) {
        const { status, body } = await dashboard.get(page, { rsc });
        assert.equal(status, 200);
        for (const hidden of ["SENTINEL", "ffff:"]) {
          assert.equal(body.includes(hidden), false, `${page} rsc=${rsc} shows ${hidden}`);
        }
        if (!rsc) {
          assert.equal(testid(body, "problem-kind"), "config", page);
          assert.match(body, /BROWSERFLEET_DASHBOARD_API_URL uses http:.*Use https:/);
        }
      }
    }
    assert.equal(api.state.requests.length, 0, "no request is sent");
  } finally {
    await dashboard.stop();
    await api.close();
  }
});

test("a redirect to another origin does not carry the key", { timeout: 90_000 }, async () => {
  const received = [];
  const other = await startFakeApi((url, request) => {
    received.push(request.headers.authorization);
    return defaultHandler(url);
  });
  const api = await startFakeApi((url) => ({
    status: 307,
    headers: { Location: `${other.url}${url.pathname}${url.search}` },
    body: "",
  }));
  const dashboard = await startDashboard({
    BROWSERFLEET_DASHBOARD_API_URL: api.url,
    BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
  });
  try {
    await dashboard.get("/workers");
    assert.deepEqual(api.state.violations, [], "the configured API gets the key");
    assert(api.state.requests.length > 0, "the configured API was called");
    assert(received.length > 0, "the redirect was followed");
    for (const authorization of received) assert.equal(authorization, undefined);
  } finally {
    await dashboard.stop();
    await api.close();
    await other.close();
  }
});

test("an API that never answers is reported as unreachable after the timeout", { timeout: 120_000 }, async () => {
  const sockets = new Set();
  const hanging = createServer(() => {});
  hanging.on("connection", (socket) => sockets.add(socket));
  hanging.listen(0, "127.0.0.1");
  await once(hanging, "listening");
  const dashboard = await startDashboard({
    BROWSERFLEET_DASHBOARD_API_URL: `http://127.0.0.1:${hanging.address().port}`,
    BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
  });
  try {
    await dashboard.get("/workers"); // compile the route first so only the timeout is measured
    const started = Date.now();
    const { body } = await dashboard.get("/workers");
    const elapsed = Date.now() - started;
    assert.equal(testid(body, "problem-kind"), "unreachable");
    assert(elapsed >= 4_500 && elapsed < 15_000, `answered after ${elapsed} ms`);
  } finally {
    await dashboard.stop();
    for (const socket of sockets) socket.destroy();
    hanging.close();
  }
});

test("API errors map to safe messages and never show the key or stack traces", { timeout: 120_000 }, async () => {
  let respond = () => envelope(401, "INVALID_API_KEY");
  const api = await startFakeApi(() => respond());
  const dashboard = await startDashboard({
    BROWSERFLEET_DASHBOARD_API_URL: api.url,
    BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
  });
  try {
    const cases = [
      [() => envelope(401, "INVALID_API_KEY"), "unauthorized", /INVALID_API_KEY/],
      [() => envelope(403, "INSUFFICIENT_SCOPE"), "forbidden", /job:read and worker:read/],
      [() => envelope(500, "INTERNAL_ERROR", "req-500"), "server", /req-500/],
      [() => ({ status: 200, body: "<html>not json" }), "invalid", /valid response/],
      [() => ({ status: 200, body: { items: "wrong" } }), "invalid", /valid response/],
    ];
    for (const [make, kind, pattern] of cases) {
      respond = make;
      const { status, body } = await dashboard.get("/workers");
      assert.equal(status, 200, kind);
      assert.equal(testid(body, "problem-kind"), kind);
      assert.match(body, pattern);
      assert.equal(body.includes(API_KEY), false);
      assert.doesNotMatch(body, /\n\s+at /);
    }
  } finally {
    await dashboard.stop();
    await api.close();
  }
});

test("a failure of the job counts shows the problem panel instead of the overview", { timeout: 120_000 }, async () => {
  let respond;
  const api = await startFakeApi((url) => (url.pathname === "/api/v1/jobs/stats" ? respond() : defaultHandler(url)));
  const dashboard = await startDashboard({
    BROWSERFLEET_DASHBOARD_API_URL: api.url,
    BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
  });
  try {
    for (const [make, kind] of [
      [() => envelope(401, "INVALID_API_KEY"), "unauthorized"],
      [() => envelope(403, "INSUFFICIENT_SCOPE"), "forbidden"],
      [() => envelope(500, "INTERNAL_ERROR"), "server"],
      [() => NO_ANSWER, "unreachable"],
    ]) {
      respond = make;
      const { status, body } = await dashboard.get("/");
      assert.equal(status, 200, kind);
      assert.equal(testid(body, "problem-kind"), kind);
      assert.equal(h1Count(body), 1, kind);
      assert.equal(testid(body, "job-count-TOTAL"), undefined, kind);
      assert.doesNotMatch(body, /cannot count jobs/, kind);
    }
  } finally {
    await dashboard.stop();
    await api.close();
  }
});

test("a key without workflow:read still works on every page but Workflows", { timeout: 90_000 }, async () => {
  const api = await startFakeApi((url) =>
    url.pathname.startsWith("/api/v1/workflows") ? envelope(403, "INSUFFICIENT_SCOPE") : defaultHandler(url),
  );
  const dashboard = await startDashboard({
    BROWSERFLEET_DASHBOARD_API_URL: api.url,
    BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
  });
  try {
    for (const page of ["/", "/jobs", `/jobs/${JOB_ID}`, "/workers", `/workers/${WORKER_ID}`, "/pools", "/settings"]) {
      const { status, body } = await dashboard.get(page);
      assert.equal(status, 200, page);
      assert.equal(testid(body, "problem-kind"), undefined, page);
    }
    assert.equal(testid((await dashboard.get("/workflows")).body, "problem-kind"), "forbidden");
  } finally {
    await dashboard.stop();
    await api.close();
  }
});

test("the API key is absent from every page's HTML and RSC payload", { timeout: 90_000 }, async () => {
  const api = await startFakeApi(defaultHandler);
  const dashboard = await startDashboard({
    BROWSERFLEET_DASHBOARD_API_URL: api.url,
    BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
  });
  try {
    const detail = "/jobs/11111111-1111-4111-8111-111111111111";
    const filtered = "/jobs?workflow_id=33333333-3333-4333-8333-333333333333";
    for (const page of [...PAGES, filtered, detail, `${detail}?events=200`, `${detail}/result`, WORKFLOW_PAGE, "/workers/22222222-2222-4222-8222-222222222222"]) {
      for (const rsc of [false, true]) {
        const { body } = await dashboard.get(page, { rsc });
        assert.equal(body.includes(API_KEY), false, `${page} rsc=${rsc}`);
        assert.equal(body.includes(api.url), false, `${page} rsc=${rsc} sends the API URL to the browser`);
      }
    }
  } finally {
    await dashboard.stop();
    await api.close();
  }
});

function sourceFiles(directory) {
  const found = [];
  for (const entry of readdirSync(directory)) {
    const path = join(directory, entry);
    if (statSync(path).isDirectory()) found.push(...sourceFiles(path));
    else if (/\.(ts|tsx)$/.test(entry)) found.push(path);
  }
  return found;
}

test("client components never import the API module and no NEXT_PUBLIC variable is used", () => {
  const files = sourceFiles(join(appDirectory, "app"));
  assert(files.length > 0);
  for (const file of files) {
    const text = readFileSync(file, "utf8");
    assert.doesNotMatch(text, /NEXT_PUBLIC_/, file);
    if (/^["']use client["']/m.test(text)) {
      assert.doesNotMatch(text, /lib\/api|process\.env/, `${file} is a client component`);
    }
  }
  const api = readFileSync(join(appDirectory, "app/lib/api.ts"), "utf8");
  assert.match(api, /^import "server-only";/m);
  assert.match(api, /method: "GET"/);
  assert.doesNotMatch(api, /method: "(POST|PUT|PATCH|DELETE)"/);
  const act = readFileSync(join(appDirectory, "app/lib/act.ts"), "utf8");
  assert.match(act, /^import "server-only";/m);
  assert.doesNotMatch(act, /API_KEY|process\.env/, "changes never use the dashboard's key");
});

test("hidden job and workflow fields are absent from every page's HTML and RSC payload", { timeout: 90_000 }, async () => {
  // Every job response here carries the fields the dashboard must not show, list rows included.
  const handler = makeHandler({
    jobs: [jobDetail(), jobDetail({ id: "99999999-0000-4000-8000-000000000001", status: "QUEUED" })],
    artifacts: [
      artifact({
        object_key: "OBJECT-KEY-HIDDEN",
        url: "https://storage.invalid/URL-HIDDEN",
        content_type: "CONTENT-TYPE-HIDDEN",
        attempt_id: "ATTEMPT-ID-HIDDEN",
      }),
    ],
  });
  const api = await startFakeApi(handler);
  const dashboard = await startDashboard({
    BROWSERFLEET_DASHBOARD_API_URL: api.url,
    BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
  });
  try {
    const filtered = "/jobs?workflow_id=33333333-3333-4333-8333-333333333333";
    for (const page of [...PAGES, filtered, `/jobs/${JOB_ID}`, `/jobs/${JOB_ID}?events=200`, `/workers/${WORKER_ID}`, WORKFLOW_PAGE]) {
      for (const rsc of [false, true]) {
        const { status, body } = await dashboard.get(page, { rsc });
        assert.equal(status, 200, `${page} rsc=${rsc}`);
        const unshown = ["OBJECT-KEY-HIDDEN", "URL-HIDDEN", "CONTENT-TYPE-HIDDEN", "ATTEMPT-ID-HIDDEN",
          "PACKAGE-REF-HIDDEN", "ENTRYPOINT-HIDDEN", "CHECKSUM-HIDDEN", "CONFIG-SCHEMA-HIDDEN"];
        for (const hidden of [SECRET_INPUT, SECRET_RESULT, "EXECUTION-HIDDEN", "REQUIREMENTS-HIDDEN", ...unshown]) {
          assert.equal(body.includes(hidden), false, `${page} rsc=${rsc} contains ${hidden}`);
        }
      }
    }
  } finally {
    await dashboard.stop();
    await api.close();
  }
});
