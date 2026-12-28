// The control-plane API of an installation with login, as far as the dashboard sees it. The four login routes are
// served from login-contract.json and accept only what it describes; every other route needs a session and
// answers from the data of that session's tenant.
import assert from "node:assert/strict";
import { randomBytes, randomUUID } from "node:crypto";
import { once } from "node:events";
import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { apiKey, job, makeHandler, poolEtag } from "./fake-api.mjs";

export const contract = JSON.parse(readFileSync(new URL("./login-contract.json", import.meta.url), "utf8"));
export const PROVIDER = "https://login.example";

const oneTime = () => randomBytes(32).toString("base64url");
const formats = Object.fromEntries(Object.entries(contract.formats).map(([name, form]) => [name, new RegExp(form)]));

/** What each role may do, as in the API's `scopes.py`. */
export const ROLE_SCOPES = {
  viewer: ["workflow:read", "job:read", "worker:read", "session:read"],
  operator: ["workflow:read", "job:read", "worker:read", "session:read", "result:read", "job:write", "worker:write", "session:use"],
  admin: [
    "workflow:read", "job:read", "worker:read", "session:read", "result:read", "job:write", "worker:write", "session:use",
    "workflow:write", "worker:provision", "pool:write", "audit:read", "key:read", "key:write", "session:write",
  ],
};
/** The API never puts these into a key that a person makes. */
export const NEVER_GIVEN = ["key:write", "trace:read", "worker:provision"];
const CHANGE = /^\/api\/v1\/workers\/([^/]+)\/(drain|enable|disable)$/;
const JOB_CHANGE = /^\/api\/v1\/jobs\/([^/]+)\/(cancel|retry)$/;
const POOL = /^\/api\/v1\/worker-pools\/([^/]+)$/;
const WORKERS_POOL = /^\/api\/v1\/workers\/([^/]+)\/pool$/;
const REVOKE = /^\/api\/v1\/api-keys\/([^/]+)\/revoke$/;
const SESSION_CHANGE = /^\/api\/v1\/sessions\/([^/]+)\/(reset|revoke)$/;
/** The changes that carry JSON. */
const isPoolChange = (method, path) =>
  (method === "POST" && path === "/api/v1/worker-pools") || (method === "PATCH" && POOL.test(path)) || (method === "PUT" && WORKERS_POOL.test(path));
const isNewKey = (method, path) => method === "POST" && path === "/api/v1/api-keys";
const refusal = (status, code) => ({ status, body: { error: { code, message: "API-MESSAGE-NOT-SHOWN" } } });

/** The answer the contract gives for an error code. */
export function contractError(code, requestId = randomUUID()) {
  const { status, details } = contract.errors[code];
  return {
    status,
    headers: { "X-Request-ID": requestId, ...(status === 401 ? contract.headers.every_401 : {}) },
    body: { error: { code, message: "API-MESSAGE-NOT-SHOWN", request_id: requestId, details } },
  };
}

/** `changes` over the contract's example. A name the contract does not have is a mistake in the test. */
function answer(route, changes = {}) {
  const { status, body } = contract.routes[route].ok;
  for (const name of Object.keys(changes)) assert(name in body, `${route} has no ${name}`);
  return { status, headers: { "X-Request-ID": randomUUID() }, body: body && { ...body, ...changes } };
}

function checkBody(route, text) {
  const { body: wanted, nullable = [] } = contract.routes[route].request;
  if (wanted === null) return text === "" ? undefined : `${route}: a body was sent`;
  const sent = JSON.parse(text);
  if (Object.keys(sent).sort().join() !== Object.keys(wanted).sort().join()) return `${route}: ${Object.keys(sent)}`;
  for (const [name, value] of Object.entries(sent)) {
    if (value === null ? !nullable.includes(name) : typeof value !== "string" || !(formats[name] ?? /^/).test(value)) {
      return `${route}: ${name} has a wrong form`;
    }
  }
  return undefined;
}

/**
 * `state.people` maps what the provider's code stands for to a person: `{ email, subject, role, tenants }`, the first
 * tenant being the usual one. `state.fail` maps a route name to a function whose answer, or promise of one, is sent instead.
 * `state.fail.change` is asked before anything is changed; undefined lets it happen. `state.secrets` holds the API keys that were made.
 * A code works once and only with the nonce and verifier of the start that `state.starts` recorded last or before.
 */
export async function startLoginApi() {
  const state = {
    requests: [],
    violations: [],
    starts: [],
    sessions: new Map(),
    usedCodes: new Set(),
    fail: {},
    secrets: [],
    people: {
      ada: { email: "ada@acme.example", subject: "1076915035", role: "operator", tenants: ["acme", "globex"] },
      bob: { email: null, subject: "bob-at-provider", role: "viewer", tenants: ["globex"] },
      cleo: { email: "cleo@acme.example", subject: "cleo-at-provider", role: "admin", tenants: ["acme"] },
    },
    tenants: {
      acme: { name: "Acme", handler: makeHandler({ jobs: [job({ workflow_name: "acme.only" })] }) },
      globex: { name: "Globex", handler: makeHandler({ jobs: [job({ workflow_name: "globex.only" })] }) },
    },
  };

  function complete(sent) {
    const start = state.starts.find(({ nonce, code_verifier }) => nonce === sent.nonce && code_verifier === sent.code_verifier);
    const person = state.people[sent.code];
    if (!start || !person || state.usedCodes.has(`${sent.code} ${sent.nonce}`)) return contractError("LOGIN_FAILED");
    if (sent.iss !== null && sent.iss !== PROVIDER) return contractError("LOGIN_FAILED");
    state.usedCodes.add(`${sent.code} ${sent.nonce}`);
    const tenant = sent.tenant ?? person.tenants[0];
    if (!person.tenants.includes(tenant)) return contractError("LOGIN_REFUSED");
    const session_token = `bf_session_${oneTime()}`;
    state.sessions.set(session_token, { person, tenant });
    return answer("complete", { session_token });
  }

  /** Drain, enable and disable as the API does them. `state.fail.change` is asked first. */
  function changeWorker(url, person, tenant) {
    const failed = state.fail.change?.(url);
    if (failed !== undefined) return failed;
    const error = (status, code) => ({ status, body: { error: { code, message: "API-MESSAGE-NOT-SHOWN" } } });
    if (!ROLE_SCOPES[person.role].includes("worker:write")) return error(403, "INSUFFICIENT_SCOPE");
    const [, id, action] = CHANGE.exec(url.pathname);
    const worker = state.tenants[tenant].handler.data.workers.find((item) => item.id === id);
    if (!worker || (action === "drain" && worker.status === "DISABLED")) return error(404, "WORKER_NOT_FOUND");
    worker.status = { drain: "DRAINING", enable: "OFFLINE", disable: "DISABLED" }[action];
    return action === "drain" ? { body: worker } : { status: 204, body: null };
  }

  /** Cancel and retry as the API does them, in its order. The other 409 answers come from `state.fail.change`. */
  function changeJob(url, person, tenant, ifMatch) {
    const failed = state.fail.change?.(url);
    if (failed !== undefined) return failed;
    const error = (status, code) => ({ status, body: { error: { code, message: "API-MESSAGE-NOT-SHOWN" } } });
    if (!ROLE_SCOPES[person.role].includes("job:write")) return error(403, "INSUFFICIENT_SCOPE");
    if (ifMatch === undefined) return error(428, "PRECONDITION_REQUIRED");
    if (!/^"[1-9]\d{0,18}"$/.test(ifMatch)) return error(400, "INVALID_IF_MATCH");
    const [, id, action] = JOB_CHANGE.exec(url.pathname);
    const { data } = state.tenants[tenant].handler;
    const detail = data.jobDetail;
    if (detail.id !== id) return error(404, "JOB_NOT_FOUND");
    if (ifMatch !== `"${detail.version}"`) return error(412, "JOB_VERSION_MISMATCH");
    const ended = ["SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED"].includes(detail.status);
    if (action === "cancel") {
      if (["CANCEL_REQUESTED", "CANCELLED"].includes(detail.status)) return { body: detail };
      if (ended) return error(409, "JOB_TERMINAL");
      detail.status = ["QUEUED", "RETRY_PENDING"].includes(detail.status) ? "CANCELLED" : "CANCEL_REQUESTED";
    } else {
      if (!["FAILED", "TIMED_OUT"].includes(detail.status)) return error(409, ended ? "JOB_TERMINAL" : "INVALID_JOB_TRANSITION");
      const confirmed = url.searchParams.get("confirm_unknown_outcome") === "true";
      if (!confirmed && data.attempts.at(-1)?.outcome_unknown) return error(409, "OUTCOME_UNKNOWN");
      detail.status = "QUEUED";
      detail.max_attempts += 1;
    }
    detail.version += 1;
    return { status: 202, headers: { ETag: `"${detail.version}"` }, body: detail };
  }

  /** Reset and revoke of a browser session as the API does them. */
  function changeSession(url, person, tenant) {
    const failed = state.fail.change?.(url);
    if (failed !== undefined) return failed;
    if (!ROLE_SCOPES[person.role].includes("session:write")) return refusal(403, "INSUFFICIENT_SCOPE");
    const [, id, action] = SESSION_CHANGE.exec(url.pathname);
    const found = state.tenants[tenant].handler.data.sessions.find((item) => item.id === id);
    if (!found) return refusal(404, "SESSION_NOT_FOUND");
    if (action === "reset") {
      if (["revoked", "expired"].includes(found.status)) return refusal(409, "SESSION_UNAVAILABLE");
      Object.assign(found, { status: found.current_job_id ? "in_use" : "available", state_version: null, restore_failed_at: null });
    } else {
      Object.assign(found, { status: "revoked", state_version: null, revoked_at: new Date().toISOString() });
    }
    return { body: found };
  }

  /** A new pool, a change of one, and a worker's pool, as the API does them. */
  async function changePools(url, method, person, tenant, ifMatch, sent) {
    const failed = await state.fail.change?.(url, method);
    if (failed !== undefined) return failed;
    if (!ROLE_SCOPES[person.role].includes("pool:write")) return refusal(403, "INSUFFICIENT_SCOPE");
    const { data } = state.tenants[tenant].handler;
    if (method === "POST") {
      if (data.pools.some(({ name }) => name === sent.name)) return refusal(409, "WORKER_POOL_NAME_CONFLICT");
      const made = { id: randomUUID(), created_at: new Date().toISOString(), ...sent };
      data.pools.push(made);
      return { status: 201, headers: { ETag: poolEtag(made) }, body: made };
    }
    if (method === "PATCH") {
      if (ifMatch === undefined) return refusal(428, "PRECONDITION_REQUIRED");
      if (!/^"[0-9a-f]{32}"$/.test(ifMatch)) return refusal(400, "INVALID_IF_MATCH");
      const found = data.pools.find(({ id }) => id === POOL.exec(url.pathname)[1]);
      if (!found) return refusal(404, "WORKER_POOL_NOT_FOUND");
      if (ifMatch !== poolEtag(found)) return refusal(412, "WORKER_POOL_VERSION_MISMATCH");
      Object.assign(found, sent);
      return { headers: { ETag: poolEtag(found) }, body: found };
    }
    const worker = data.workers.find(({ id }) => id === WORKERS_POOL.exec(url.pathname)[1]);
    if (!worker) return refusal(404, "WORKER_NOT_FOUND");
    if (sent.pool_id !== null && !data.pools.some(({ id }) => id === sent.pool_id)) return refusal(404, "WORKER_POOL_NOT_FOUND");
    worker.pool_id = sent.pool_id;
    return { body: worker };
  }

  /** Making and revoking API keys under the rules for people (ADR-0014). */
  async function changeKeys(url, person, tenant, sent) {
    const failed = await state.fail.change?.(url);
    if (failed !== undefined) return failed;
    const held = ROLE_SCOPES[person.role];
    if (!held.includes("key:write")) return refusal(403, "INSUFFICIENT_SCOPE");
    const { data } = state.tenants[tenant].handler;
    if (sent === undefined) {
      const key = data.keys.find(({ id }) => id === REVOKE.exec(url.pathname)[1]);
      if (!key) return refusal(404, "API_KEY_NOT_FOUND");
      if (!key.scopes.every((scope) => held.includes(scope))) return refusal(403, "API_KEY_SCOPE_NOT_HELD");
      key.status = "revoked";
      return { status: 204, body: null };
    }
    if ("role" in sent === "scopes" in sent) return refusal(422, "VALIDATION_ERROR");
    const scopes = sent.scopes ?? ROLE_SCOPES[sent.role];
    if (!scopes.every((scope) => held.includes(scope) && !NEVER_GIVEN.includes(scope))) return refusal(403, "API_KEY_SCOPE_NOT_HELD");
    const ends = Date.parse(sent.expires_at);
    if (!(ends > Date.now() && ends <= Date.now() + 90 * 86_400_000)) return refusal(403, "API_KEY_EXPIRY_NOT_ALLOWED");
    const secret = `bf_${oneTime()}`;
    state.secrets.push(secret);
    const made = apiKey({ id: randomUUID(), name: sent.name, key_prefix: secret.slice(0, 16), scopes, expires_at: sent.expires_at });
    data.keys.push(made);
    return { status: 201, headers: { "Cache-Control": "no-store" }, body: { api_key: made, secret } };
  }

  function handle(url, request, body) {
    const withJson = isPoolChange(request.method, url.pathname) || isNewKey(request.method, url.pathname);
    const route = Object.keys(contract.routes).find(
      (name) => contract.routes[name].path === url.pathname && contract.routes[name].method === request.method,
    );
    if (route) {
      const wrong = checkBody(route, body);
      if (wrong) state.violations.push(wrong);
      if (body && request.headers["content-type"] !== "application/json") state.violations.push(`${route}: not sent as JSON`);
    } else if (withJson) {
      if (request.headers["content-type"] !== "application/json") state.violations.push(`${url.pathname}: not sent as JSON`);
    } else if (request.method === "POST" && [CHANGE, JOB_CHANGE, REVOKE, SESSION_CHANGE].some((path) => path.test(url.pathname))) {
      if (body !== "") state.violations.push(`${url.pathname}: a body was sent`);
    } else if (request.method !== "GET") state.violations.push(`${request.method} ${url.pathname}`);

    if (route === "start" || route === "complete") {
      if (request.headers.authorization !== undefined) state.violations.push(`${route}: Authorization was sent`);
      if (state.fail[route]) return state.fail[route]();
      if (route === "complete") return complete(JSON.parse(body));
      const start = { state: oneTime(), nonce: oneTime(), code_verifier: oneTime() };
      state.starts.push(start);
      return answer("start", { ...start, authorization_url: `${PROVIDER}/authorize?client_id=browserfleet&state=${start.state}` });
    }

    const token = request.headers.authorization?.replace(/^Bearer /, "");
    if (!formats.session_token.test(token ?? "")) state.violations.push(`no session on ${url.pathname}`);
    if (route && state.fail[route]) return state.fail[route]();
    const session = state.sessions.get(token);
    if (!session) return contractError("INVALID_SESSION");
    const { person, tenant } = session;
    if (route === "logout") {
      state.sessions.delete(token);
      return answer("logout");
    }
    if (route === "session") {
      const example = contract.routes.session.ok.body;
      return answer("session", {
        user: { ...example.user, email: person.email, subject: person.subject },
        tenant: { ...example.tenant, slug: tenant, name: state.tenants[tenant].name },
        role: person.role,
        scopes: ROLE_SCOPES[person.role],
        other_tenants: person.tenants
          .filter((slug) => slug !== tenant)
          .map((slug) => ({ slug, name: state.tenants[slug].name })),
      });
    }
    if (isPoolChange(request.method, url.pathname)) {
      return changePools(url, request.method, person, tenant, request.headers["if-match"], JSON.parse(body));
    }
    if (isNewKey(request.method, url.pathname)) return changeKeys(url, person, tenant, JSON.parse(body));
    if (request.method === "POST") {
      if (REVOKE.test(url.pathname)) return changeKeys(url, person, tenant);
      if (SESSION_CHANGE.test(url.pathname)) return changeSession(url, person, tenant);
      if (JOB_CHANGE.test(url.pathname)) return changeJob(url, person, tenant, request.headers["if-match"]);
      return changeWorker(url, person, tenant);
    }
    if (url.pathname.startsWith("/api/v1/api-keys") && !ROLE_SCOPES[person.role].includes("key:read")) return refusal(403, "INSUFFICIENT_SCOPE");
    return state.fail.data?.(url) ?? state.tenants[tenant].handler(url) ?? { status: 404, body: { error: { code: "NOT_FOUND" } } };
  }

  const server = createServer(async (request, response) => {
    let body = "";
    for await (const chunk of request.setEncoding("utf8")) body += chunk;
    const url = new URL(request.url ?? "/", "http://fake");
    state.requests.push({
      method: request.method,
      path: url.pathname,
      search: url.search,
      authorization: request.headers.authorization,
      ifMatch: request.headers["if-match"],
      body,
    });
    let result;
    try {
      result = await handle(url, request, body);
    } catch (error) {
      state.violations.push(String(error));
      result = { status: 500, body: {} };
    }
    response.writeHead(result.status ?? 200, { "Content-Type": "application/json", ...(result.headers ?? {}) });
    response.end(result.body === null ? undefined : JSON.stringify(result.body));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  return {
    url: `http://127.0.0.1:${server.address().port}`,
    state,
    calls: (method, path) => state.requests.filter((sent) => sent.method === method && sent.path === path),
    async close() {
      server.closeAllConnections();
      await new Promise((resolve) => server.close(resolve));
    },
  };
}

/**
 * As much of a browser as login needs: it keeps the cookies by the rules for `Secure` and `__Host-`, sends the
 * headers a browser sends and does not follow redirects by itself. `origin` is where the person is; `base` is where
 * the server really listens, so that an https address can be tested without a certificate.
 */
export function openBrowser(ask, base, origin) {
  const jar = new Map();
  const { host, protocol } = new URL(origin);

  function keep(line) {
    const [pair, ...attributes] = line.split(/;\s*/);
    const name = pair.slice(0, pair.indexOf("="));
    const flags = Object.fromEntries(attributes.map((part) => {
      const [key, value = true] = part.split("=");
      return [key.toLowerCase(), value];
    }));
    if (flags.secure && protocol !== "https:") return;
    if (name.startsWith("__Host-") && !(flags.secure && flags.path === "/" && !("domain" in flags))) return;
    if (flags["max-age"] === "0") jar.delete(name);
    else jar.set(name, { value: pair.slice(pair.indexOf("=") + 1), flags });
  }

  async function send(path, { method = "GET", headers = {}, from = origin, dest = "document", body } = {}) {
    const cookies = [...jar].map(([name, { value }]) => `${name}=${value}`).join("; ");
    const response = await ask(base, path, {
      host,
      method,
      body,
      headers: {
        ...(dest === null ? {} : { "Sec-Fetch-Dest": dest }),
        ...(cookies ? { Cookie: cookies } : {}),
        ...(method === "POST" && from !== null ? { Origin: from } : {}),
        ...headers,
      },
    });
    const setCookies = response.headers["set-cookie"] ?? [];
    setCookies.forEach(keep);
    // Next asks for its own cache mark on an RSC request without one. The real client sends it at once.
    const marked = response.status === 307 && headers.RSC && new URL(response.headers.location, base);
    if (marked && marked.searchParams.has("_rsc") && !path.includes("_rsc=")) {
      return send(`${marked.pathname}${marked.search}`, { method, headers, from, dest });
    }
    return { ...response, setCookies, location: response.headers.location };
  }

  return {
    jar,
    get: (path, options) => send(path, options),
    post: (path, options) => send(path, { ...options, method: "POST" }),
    /** Press the button and let the provider send the browser back. Returns the answer to the callback. */
    async logIn(person = "ada", { next, tenant } = {}) {
      const query = new URLSearchParams({ ...(next ? { next } : {}), ...(tenant ? { tenant } : {}) });
      const started = await send(`/auth/start${query.size ? `?${query}` : ""}`, { method: "POST" });
      assert.equal(started.status, 303, started.body);
      const state = new URL(started.location).searchParams.get("state");
      assert(state, `no state in ${started.location}`);
      return send(`/auth/callback?${new URLSearchParams({ code: person, state })}`);
    },
  };
}
