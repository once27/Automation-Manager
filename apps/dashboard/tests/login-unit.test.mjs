// The parts of login that need no server: settings, the Origin check, return addresses, cookies and the contract.
import assert from "node:assert/strict";
import test from "node:test";
import { parsePerson } from "../app/lib/guards.ts";
import { loginMode } from "../app/lib/hosts.ts";
import {
  cookieFlags,
  cookieNames,
  isLoginProblem,
  isSubject,
  localPath,
  loginPath,
  packAttempt,
  parseLoginSession,
  parseLoginStart,
  sameState,
  unpackAttempt,
} from "../app/lib/login.ts";
import { isOwnOrigin, refuseForeignOrigin } from "../app/lib/origin.ts";
import { contract } from "./support/login-api.mjs";

const mode = (auth, url, key) =>
  loginMode({ BROWSERFLEET_DASHBOARD_AUTH: auth, BROWSERFLEET_DASHBOARD_URL: url, BROWSERFLEET_DASHBOARD_API_KEY: key });

test("without the setting, or with key, nothing changes", () => {
  for (const auth of [undefined, "", "  ", "key", " key "]) {
    assert.deepEqual(mode(auth, undefined, "bf_secret"), { kind: "key" });
    assert.deepEqual(mode(auth, "not an address", undefined), { kind: "key" });
  }
});

test("login mode takes the origin from the setting and is secure only with https", () => {
  assert.deepEqual(mode("oidc", "https://Fleet.example/"), { kind: "oidc", origin: "https://fleet.example", secure: true });
  assert.deepEqual(mode("oidc", "https://fleet.example:8443"), {
    kind: "oidc",
    origin: "https://fleet.example:8443",
    secure: true,
  });
  for (const local of ["http://localhost:3000", "http://127.0.0.1:3000", "http://[::1]:3000"]) {
    assert.deepEqual(mode(" oidc ", local), { kind: "oidc", origin: local, secure: false });
  }
});

test("login mode never falls back to the key, and no message repeats a value", () => {
  for (const [auth, url, key, named] of [
    ["oidc", "https://fleet.example", "SENTINEL", /BROWSERFLEET_DASHBOARD_API_KEY/],
    ["oidc", undefined, undefined, /BROWSERFLEET_DASHBOARD_URL/],
    ["oidc", " ", undefined, /BROWSERFLEET_DASHBOARD_URL/],
    ["oidc", "http://SENTINEL.example", undefined, /https:/],
    ["oidc", "https://SENTINEL.example/path", undefined, /not a usable address/],
    ["oidc", "https://user:SENTINEL@fleet.example", undefined, /not a usable address/],
    ["oidc", "SENTINEL", undefined, /not a usable address/],
    ["SENTINEL", "https://fleet.example", undefined, /must be key or oidc/],
    ["OIDC", "https://fleet.example", undefined, /must be key or oidc/],
    ["off", "https://fleet.example", "SENTINEL", /must be key or oidc/],
  ]) {
    const found = mode(auth, url, key);
    assert.equal(found.kind, "misconfigured", `${auth} ${url} ${key}`);
    assert.match(found.message, named);
    assert.doesNotMatch(found.message, /sentinel/i);
  }
});

test("only the dashboard's own origin passes, and a missing one does not", () => {
  const own = "https://fleet.example";
  assert.equal(isOwnOrigin(own, own), true);
  assert.equal(refuseForeignOrigin(new Headers({ Origin: own }), own), null);
  for (const foreign of [
    null,
    "",
    "null",
    "http://fleet.example",
    "https://fleet.example:444",
    "https://fleet.example/",
    "https://fleet.example.evil.example",
    "https://evil.example",
    `${own}, https://evil.example`,
  ]) {
    assert.equal(isOwnOrigin(foreign, own), false, String(foreign));
    const answer = refuseForeignOrigin(new Headers(foreign === null ? {} : { Origin: foreign }), own);
    assert.equal(answer.status, 403, String(foreign));
    assert.equal(answer.headers.get("cache-control"), "no-store");
  }
});

test("the return address stays on the dashboard", () => {
  for (const [good, expected = good] of [
    ["/"],
    ["/jobs"],
    ["/jobs/1?events=200"],
    ["/jobs?status=FAILED&next=https://evil.example"],
    ["/jobs#part", "/jobs"],
    ["/a/../workers", "/workers"],
    ["/authors"],
    ["/logins"],
  ]) {
    assert.equal(localPath(good), expected);
  }
  for (const bad of [
    undefined,
    null,
    "",
    "jobs",
    ["/jobs", "/workers"],
    "//evil.example",
    "///evil.example",
    "/\\evil.example",
    "\\\\evil.example",
    "/\t/evil.example",
    "/\n/evil.example",
    "\t//evil.example",
    " //evil.example",
    "/.//evil.example",
    "/x/..//evil.example",
    "/%2e//evil.example",
    "https://evil.example",
    "https:evil.example",
    "javascript:alert(1)",
    "@evil.example",
    "/login",
    "/login?next=/login",
    "/LOGIN/",
    "/auth/logout",
    "/x/../auth/callback?code=1",
    `/${"a".repeat(1024)}`,
    `/${"ü".repeat(400)}`,
  ]) {
    assert.equal(localPath(bad), "/", JSON.stringify(bad));
  }
});

test("the attempt survives its cookie, and a changed cookie gives nothing or safe values", () => {
  const { state, nonce, code_verifier } = contract.routes.start.ok.body;
  const attempt = { state, nonce, code_verifier, next: "/jobs?status=FAILED", tenant: "acme" };
  const cookie = packAttempt(attempt);
  assert.match(cookie, /^[A-Za-z0-9_-]+$/, "needs no encoding in a cookie");
  assert.deepEqual(unpackAttempt(cookie), attempt);
  assert(packAttempt({ ...attempt, next: `/${"a".repeat(1023)}`, tenant: "t".repeat(100) }).length < 3000);
  for (const broken of [undefined, "", "junk", packAttempt(null), packAttempt([]), packAttempt("x"), packAttempt(7)]) {
    assert.equal(unpackAttempt(broken), null, String(broken));
  }
  for (const part of ["state", "nonce", "code_verifier"]) {
    for (const value of [undefined, "", "short", 7, `${state}x`]) {
      assert.equal(unpackAttempt(packAttempt({ ...attempt, [part]: value })), null, part);
    }
  }
  assert.deepEqual(unpackAttempt(packAttempt({ ...attempt, next: "//evil.example", tenant: "NO/PE" })), {
    ...attempt,
    next: "/",
    tenant: null,
  });
});

test("states are equal only when every character is", () => {
  const { state } = contract.routes.start.ok.body;
  assert.equal(sameState(state, state), true);
  for (const other of ["", state.slice(1), `${state} `, state.toLowerCase(), contract.routes.start.ok.body.nonce]) {
    assert.equal(sameState(other, state), false);
  }
});

test("cookies are HttpOnly and Lax, and __Host- goes only with Secure", () => {
  assert.deepEqual(cookieFlags(true), { httpOnly: true, secure: true, sameSite: "lax", path: "/" });
  assert.deepEqual(cookieFlags(false), { httpOnly: true, secure: false, sameSite: "lax", path: "/" });
  assert(Object.values(cookieNames(true)).every((name) => name.startsWith("__Host-bf_")));
  assert(Object.values(cookieNames(false)).every((name) => name.startsWith("bf_")));
});

test("the dashboard reads the answers of the contract", () => {
  const { start, complete, session } = contract.routes;
  assert.deepEqual(parseLoginStart(start.ok.body), start.ok.body);
  assert.equal(parseLoginSession(complete.ok.body), complete.ok.body.session_token);
  const { user, tenant, role, other_tenants } = session.ok.body;
  assert.deepEqual(parsePerson(session.ok.body), { name: user.email, tenant: tenant.name, role, scopes: session.ok.body.scopes, others: other_tenants });
  for (const scopes of [undefined, null, "worker:write", [1, null]]) {
    assert.deepEqual(parsePerson({ ...session.ok.body, scopes }).scopes, [], "nothing readable allows nothing");
  }
  assert.equal(parsePerson({ ...session.ok.body, user: { ...user, email: null } }).name, user.subject);
  assert.equal(isSubject(contract.errors.LOGIN_REFUSED.details.subject), true);
});

test("the contract's own examples have the forms it asks for, and every error it names exists", () => {
  const check = (value, where) => {
    if (Array.isArray(value)) return value.forEach((item) => check(item, where));
    if (typeof value !== "object" || value === null) return;
    for (const [name, part] of Object.entries(value)) {
      if (typeof part === "string" && contract.formats[name]) {
        assert.match(part, new RegExp(contract.formats[name]), `${where}.${name}`);
      }
      check(part, `${where}.${name}`);
    }
  };
  for (const [name, route] of Object.entries(contract.routes)) {
    check(route.ok.body, name);
    check(route.request.body, name);
    for (const code of route.errors) assert(contract.errors[code], `${name}: ${code}`);
  }
});

test("answers without a part, or with one in another form, are not used", () => {
  const start = contract.routes.start.ok.body;
  for (const change of [
    { state: "short" },
    { nonce: undefined },
    { code_verifier: null },
    { authorization_url: "javascript:alert(1)" },
    { authorization_url: "//evil.example" },
    { authorization_url: "https://" },
    { authorization_url: 7 },
  ]) {
    assert.equal(parseLoginStart({ ...start, ...change }), undefined, JSON.stringify(change));
  }
  for (const body of [undefined, null, "x", [], {}, { session_token: "bf_other" }, { session_token: "bf_session_a b" }]) {
    assert.equal(parseLoginStart(body), undefined);
    assert.equal(parseLoginSession(body), undefined);
    assert.equal(parsePerson(body), undefined);
  }
});

test("the login page's address holds only known words, a request ID and a local path", () => {
  assert.equal(loginPath(), "/login");
  assert.equal(loginPath({ next: "/" }), "/login");
  assert.equal(loginPath({ next: "/jobs?a=1&b=2", problem: "busy" }), "/login?problem=busy&next=%2Fjobs%3Fa%3D1%26b%3D2");
  const ref = "0b9d1f0e-1111-4222-8333-444455556666";
  assert.equal(loginPath({ notice: "logged_out", ref }), `/login?notice=logged_out&ref=${ref}`);
  assert.equal(loginPath({ ref: "call 0800" }), "/login");
  for (const name of ["constructor", "toString", "__proto__", "", undefined, ["busy"]]) assert.equal(isLoginProblem(name), false);
});
