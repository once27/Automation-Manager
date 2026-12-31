import assert from "node:assert/strict";
import { once } from "node:events";
import { request } from "node:http";
import { connect } from "node:net";
import { setTimeout as delay } from "node:timers/promises";

/** One request with exactly this `Host` header, which fetch() does not promise to send as given. */
export async function ask(base, path, { host, method = "GET", headers = {}, body } = {}) {
  const outgoing = request(`${base}${path}`, {
    method,
    headers: { ...headers, ...(host === undefined ? {} : { Host: host }) },
    // Otherwise Node replaces an empty Host with the address it connects to.
    setHost: host === undefined,
    agent: false,
    signal: AbortSignal.timeout(55_000),
  });
  outgoing.end(body);
  const [response] = await once(outgoing, "response");
  let text = "";
  for await (const chunk of response.setEncoding("utf8")) text += chunk;
  return { status: response.statusCode, headers: response.headers, body: text };
}

/** As `ask`, but waits until the server listens, so that a test can choose the very first request. */
export async function askWhenUp(dashboard, path, options) {
  const deadline = Date.now() + 55_000;
  for (;;) {
    try {
      return await ask(dashboard.base, path, options);
    } catch (error) {
      if (error.code !== "ECONNREFUSED" || Date.now() > deadline) {
        throw new Error(`No answer to ${path}: ${error}. Output:\n${dashboard.output()}`);
      }
      await delay(250);
    }
  }
}

/** Send these header lines as they are and return the whole answer as text. */
async function askRaw(base, lines) {
  const { hostname, port } = new URL(base);
  const socket = connect(Number(port), hostname);
  socket.setTimeout(55_000, () => socket.destroy(new Error("no answer")));
  socket.write([...lines, "Connection: close", "", ""].join("\r\n"));
  let text = "";
  for await (const chunk of socket.setEncoding("utf8")) text += chunk;
  return text;
}

function assertHeaders(response, what) {
  assert.equal(response.headers["content-security-policy"], "frame-ancestors 'none'", what);
  assert.equal(response.headers["referrer-policy"], "same-origin", what);
  assert.equal(response.headers["x-content-type-options"], "nosniff", what);
}

/** The request was refused with the text of proxy.ts, and nobody asked the API anything. */
export function assertRefused(response, what) {
  assert.equal(response.status, 421, `${what}: ${response.body.slice(0, 200)}`);
  assert.match(response.body, /^The dashboard does not answer to this host name\./, what);
  assert.equal(response.body.includes("evil"), false, `${what}: the name is repeated`);
  assert.match(response.headers["content-type"], /^text\/plain/, what);
  assert.equal(response.headers["cache-control"], "no-store", what);
  assertHeaders(response, what);
}

/**
 * The Host check of a running dashboard. `publicName` is the host in its BROWSERFLEET_DASHBOARD_URL, if set.
 * The same checks run under `next dev` (hosts.test.mjs) and `next start` (build.test.mjs).
 */
export async function assertHostCheck(dashboard, api, { publicName, jobPath }) {
  const { base } = dashboard;
  const { port } = new URL(base);
  const before = api.state.requests.length;

  for (const host of [
    "evil.example",
    `evil.example:${port}`,
    `127.0.0.1.evil.example:${port}`,
    `localhost.evil.example:${port}`,
    "0.0.0.0",
    "[::2]",
    "localhost@evil.example",
    "",
    ...(publicName ? [`${publicName}.evil.example`, `evil-${publicName}`] : ["fleet.example"]),
  ]) {
    assertRefused(await ask(base, "/", { host }), `Host "${host}"`);
  }

  // Every kind of request, not only pages.
  for (const [what, path, options] of [
    ["a page", jobPath, {}],
    ["an RSC request", jobPath, { headers: { RSC: "1" } }],
    ["an RSC prefetch", `${jobPath}?_rsc=abc`, { headers: { RSC: "1", "Next-Router-Prefetch": "1" } }],
    [
      "a server action",
      "/",
      { method: "POST", headers: { "Next-Action": "0".repeat(42), "Content-Type": "text/plain" }, body: "[]" },
    ],
    ["a page that does not exist", "/no-such-page", {}],
    ["a file that does not exist", "/favicon.ico", {}],
  ]) {
    assertRefused(await ask(base, path, { ...options, host: "evil.example" }), what);
  }

  // Headers that a proxy may add, or that Next itself uses, change nothing.
  for (const headers of [
    { "X-Forwarded-Host": `localhost:${port}` },
    { "X-Forwarded-Host": publicName ?? "localhost" },
    { Forwarded: "host=localhost" },
    { "x-middleware-subrequest": "proxy:proxy:proxy:proxy:proxy" },
    { "x-middleware-next": "1" },
    { "x-prerender-revalidate": "development-id" },
  ]) {
    const what = JSON.stringify(headers);
    assertRefused(await ask(base, jobPath, { host: "evil.example", headers }), what);
  }

  // HTTP/1.0 may leave the header out (Node itself answers 400 to that in HTTP/1.1). Of two, Node keeps the first.
  assert.match(await askRaw(base, ["GET / HTTP/1.0"]), /^HTTP\/1\.1 421 /, "no Host header");
  assert.match(
    await askRaw(base, ["GET / HTTP/1.1", "Host: evil.example", `Host: localhost:${port}`]),
    /^HTTP\/1\.1 421 /,
    "two Host headers",
  );
  assert.equal(api.state.requests.length, before, "a refused request asks the API nothing");

  for (const host of [
    `127.0.0.1:${port}`,
    `LocalHost:${port}`,
    "localhost.",
    "[::1]:3000",
    ...(publicName ? [publicName, `${publicName.toUpperCase()}:443`, `${publicName}.:8443`] : []),
  ]) {
    const response = await ask(base, "/", { host, headers: { "X-Forwarded-Host": "evil.example" } });
    assert.equal(response.status, 200, `Host "${host}"`);
    assertHeaders(response, `Host "${host}"`);
    assert.match(response.headers["cache-control"], /no-store/, `Host "${host}"`);
  }
  assert(api.state.requests.length > before, "an answered request does ask the API");

  const missing = await ask(base, "/no-such-page");
  assert.equal(missing.status, 404);
  assertHeaders(missing, "a page that does not exist");
  assert.match(missing.headers["cache-control"], /no-store/);
}

/** Built files are refused like pages, and keep their long cache time when they are answered. */
export async function assertBuiltFilesChecked(dashboard) {
  const page = await ask(dashboard.base, "/");
  const file = page.body.match(/"(\/_next\/static\/[^"?]+\.css)/)?.[1];
  assert(file, "the page names a stylesheet");
  assertRefused(await ask(dashboard.base, file, { host: "evil.example" }), file);
  const answered = await ask(dashboard.base, file);
  assert.equal(answered.status, 200);
  assertHeaders(answered, file);
  assert.match(answered.headers["cache-control"], /immutable/);
}
