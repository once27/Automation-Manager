// The Host check (proxy.ts, app/lib/hosts.ts) and the response headers (next.config.ts). The same requests are
// sent to a production build in build.test.mjs, which also shows that the address is read when the server starts.
import assert from "node:assert/strict";
import test from "node:test";
import { hostRefusal } from "../app/lib/hosts.ts";
import { startDashboard } from "./support/dashboard.mjs";
import { API_KEY, JOB_ID, defaultHandler, startFakeApi } from "./support/fake-api.mjs";
import { askWhenUp, assertHostCheck, assertRefused } from "./support/hosts.mjs";

test("an unknown Host is refused on pages, RSC and actions", { timeout: 180_000 }, async () => {
  const api = await startFakeApi(defaultHandler);
  const dashboard = await startDashboard({
    BROWSERFLEET_DASHBOARD_API_URL: api.url,
    BROWSERFLEET_DASHBOARD_API_KEY: API_KEY,
  });
  try {
    // First of all: proxy.ts sees the Host header as it was sent, not the address the server was started with
    // and not X-Forwarded-Host. If this fails, nothing else in this file means anything.
    const first = await askWhenUp(dashboard, "/", {
      host: "evil.example",
      headers: { "X-Forwarded-Host": new URL(dashboard.base).host },
    });
    assertRefused(first, "the first request");
    await assertHostCheck(dashboard, api, { jobPath: `/jobs/${JOB_ID}` });
    assert.deepEqual(api.state.violations, []);
  } finally {
    await dashboard.stop();
    await api.close();
  }
});

const UNKNOWN = /^The dashboard does not answer to this host name\./;
const UNUSABLE = /^BROWSERFLEET_DASHBOARD_URL is not a usable address/;

test("this machine is always answered, however its name is written", () => {
  for (const configured of [undefined, "", "  ", "https://fleet.example", "not an address"]) {
    for (const host of [
      "localhost",
      "localhost:3000",
      "LOCALHOST:3000",
      "localhost.:3000",
      "localhost:",
      "127.0.0.1",
      "127.0.0.1:65535",
      "127.0.0.1.",
      "127.8.9.10:3000",
      "[::1]",
      "[::1]:3000",
      "[0:0:0:0:0:0:0:1]:3000",
    ]) {
      assert.equal(hostRefusal(host, configured), null, `${host} with ${configured}`);
    }
  }
});

test("without BROWSERFLEET_DASHBOARD_URL nothing else is answered", () => {
  for (const host of [
    null,
    "",
    ".",
    ":3000",
    "evil.example",
    "localhost.evil.example",
    "127.0.0.1.evil.example",
    "evil.example.localhost",
    "localhost..",
    "localhost:3000:3000",
    "localhost:99999",
    "localhost:http",
    "localhost@evil.example",
    "evil.example/localhost",
    "evil.example#localhost",
    "evil.example?localhost",
    "evil.example\\localhost",
    "localhost, evil.example",
    "localhost evil.example",
    "http://localhost",
    "%6cocalhost",
    "0.0.0.0",
    "[::]",
    "[::ffff:127.0.0.1]",
    "[::1%25lo]",
    "::1",
    "10.0.0.5:3000",
    "128.0.0.1",
  ]) {
    for (const configured of [undefined, "", "  "]) assert.match(hostRefusal(host, configured), UNKNOWN, String(host));
  }
});

test("BROWSERFLEET_DASHBOARD_URL adds exactly its own host, on any port", () => {
  const named = " https://Fleet.Example:8443/ ";
  for (const host of ["fleet.example", "FLEET.example:8443", "fleet.example.", "fleet.example:3000"]) {
    assert.equal(hostRefusal(host, named), null, host);
  }
  for (const host of [null, "example", "a.fleet.example", "fleet.example.evil.example", "evil-fleet.example", "fleet.example.."]) {
    assert.match(hostRefusal(host, named), UNKNOWN, String(host));
  }
  assert.equal(hostRefusal("10.0.0.5:3000", "http://10.0.0.5:3000"), null);
  assert.match(hostRefusal("10.0.0.6:3000", "http://10.0.0.5:3000"), UNKNOWN);
  assert.equal(hostRefusal("[fd00::1]:3000", "http://[fd00:0::1]:3000"), null);
  // Browsers send the encoded form of a name with other letters.
  assert.equal(hostRefusal("xn--mnchen-3ya.example", "https://münchen.example"), null);
});

test("an unusable BROWSERFLEET_DASHBOARD_URL allows no other host and is not repeated", () => {
  for (const configured of [
    "fleet.example",
    "fleet.example:443",
    "ftp://fleet.example",
    "https://",
    "https://user:SENTINEL@fleet.example",
    "https://fleet.example/SENTINEL",
    "https://fleet.example?",
    "https://fleet.example#SENTINEL",
    "https://fleet.example, https://other.example",
    "*",
  ]) {
    for (const host of ["fleet.example", "evil.example", null]) {
      const refusal = hostRefusal(host, configured);
      assert.match(refusal, UNUSABLE, `${host} with ${configured}`);
      assert.equal(refusal.includes("SENTINEL"), false);
    }
  }
});
