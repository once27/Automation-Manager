// The parts of login that need neither a request nor the network: cookies, return addresses, and what a person is
// told when a login does not work. No imports but Node's own, so tests can load this file directly.
import { createHash, timingSafeEqual } from "node:crypto";

type Secrets = { state: string; nonce: string; code_verifier: string };

/** A login that has begun: what the callback needs, kept in the browser that began it. */
export type LoginAttempt = Secrets & { next: string; tenant: string | null };

/** The API's answer to the start of a login. */
export type LoginStart = Secrets & { authorization_url: string };

export const ATTEMPT_SECONDS = 600;
/** proxy.ts puts the path that was asked for here, for the link that leads back to it. */
export const PATH_HEADER = "x-dashboard-path";
const MAX_PATH = 1024;
const ONE_TIME_VALUE = /^[A-Za-z0-9_-]{43}$/;
const SESSION_TOKEN = /^bf_session_[A-Za-z0-9_-]{43}$/;
const TENANT_SLUG = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
const REQUEST_ID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;

/**
 * `__Host-` makes the browser refuse the cookie unless it is Secure, for this host only and for every path, so a
 * neighbouring host name cannot plant one. It needs https, so http (this machine only) goes without.
 */
export function cookieNames(secure: boolean) {
  const prefix = secure ? "__Host-" : "";
  return { session: `${prefix}bf_session`, attempt: `${prefix}bf_login`, refused: `${prefix}bf_refused` };
}

/**
 * The same flags when a cookie is set and when it is removed: a browser ignores the removal of a `__Host-` cookie
 * that is not itself Secure. Lax, because the provider's redirect back and a link to a job come from other sites.
 */
export function cookieFlags(secure: boolean) {
  return { httpOnly: true, secure, sameSite: "lax", path: "/" } as const;
}

/** A state, nonce or code verifier as the API makes them. */
export function isOneTimeValue(value: unknown): value is string {
  return typeof value === "string" && ONE_TIME_VALUE.test(value);
}

export function isSessionToken(value: unknown): value is string {
  return typeof value === "string" && SESSION_TOKEN.test(value);
}

export function isTenantSlug(value: unknown): value is string {
  return typeof value === "string" && value.length <= 100 && TENANT_SLUG.test(value);
}

/** The API's request ID, which finds the reason in its log. Only its exact form: the value comes from a link. */
export function isRequestId(value: unknown): value is string {
  return typeof value === "string" && REQUEST_ID.test(value);
}

/** The provider's ID of a person: printable ASCII, at most 255 characters. */
export function isSubject(value: unknown): value is string {
  return typeof value === "string" && value.length <= 255 && /^[\x20-\x7e]+$/.test(value) && value.trim() !== "";
}

/** The start of a login. Every part is needed, and the address must be one a browser can be sent to. */
export function parseLoginStart(value: unknown): LoginStart | undefined {
  const { authorization_url, state, nonce, code_verifier } = (value ?? {}) as Record<string, unknown>;
  if (!isOneTimeValue(state) || !isOneTimeValue(nonce) || !isOneTimeValue(code_verifier)) return undefined;
  if (typeof authorization_url !== "string" || !/^https?:\/\//.test(authorization_url)) return undefined;
  return URL.canParse(authorization_url) ? { authorization_url, state, nonce, code_verifier } : undefined;
}

/** The session token of a finished login. The API shows it this once. */
export function parseLoginSession(value: unknown): string | undefined {
  const { session_token } = (value ?? {}) as Record<string, unknown>;
  return isSessionToken(session_token) ? session_token : undefined;
}

export function packAttempt(attempt: LoginAttempt): string {
  return Buffer.from(JSON.stringify(attempt)).toString("base64url");
}

export function unpackAttempt(cookie: string | undefined): LoginAttempt | null {
  if (!cookie) return null;
  let found: Partial<Record<keyof LoginAttempt, unknown>> | null;
  try {
    found = JSON.parse(Buffer.from(cookie, "base64url").toString("utf8"));
  } catch {
    return null;
  }
  if (typeof found !== "object" || found === null) return null;
  const { state, nonce, code_verifier, next, tenant } = found;
  if (!isOneTimeValue(state) || !isOneTimeValue(nonce) || !isOneTimeValue(code_verifier)) return null;
  return { state, nonce, code_verifier, next: localPath(next), tenant: isTenantSlug(tenant) ? tenant : null };
}

/** Takes the same time wherever the first difference is. */
export function sameState(received: string, expected: string): boolean {
  const digest = (value: string) => createHash("sha256").update(value).digest();
  return timingSafeEqual(digest(received), digest(expected));
}

/**
 * The page to go to after the login: a path of this dashboard, else the overview. The value comes from a link, so
 * it is read the way a browser reads it ("//host", "/\host" and "/<tab>/host" are other sites) and checked again
 * after that, because "/.//host" becomes "//host". Login's own addresses would lead in a circle.
 */
export function localPath(value: unknown): string {
  const home = "/";
  if (typeof value !== "string" || !value.startsWith("/") || value.length > MAX_PATH) return home;
  const base = "http://dashboard.invalid";
  let url: URL;
  try {
    url = new URL(value, base);
  } catch {
    return home;
  }
  if (url.origin !== base || url.pathname.startsWith("//")) return home;
  if (/^\/(?:login|auth)(?:\/|$)/i.test(url.pathname)) return home;
  const path = `${url.pathname}${url.search}`;
  return path.length > MAX_PATH ? home : path;
}

/** Every reason the login page can show. The address holds only the word; the texts are fixed here. */
export const LOGIN_PROBLEMS = {
  restart: "This login was already used, is too old, or was started in another browser or tab. Please log in again.",
  cancelled: "The login was stopped at the identity provider. You can try again.",
  failed: "The login did not work. Please try again. If it fails again, tell whoever runs BrowserFleet for you.",
  refused:
    "You have no access. Your identity provider knows you, but no rule lets you into BrowserFleet, or into the tenant you chose. Ask whoever runs BrowserFleet for you.",
  provider: "The identity provider does not answer properly. Please try again in a minute.",
  busy: "Too many people are logging in right now. Please try again in a moment.",
  off: "Login is not set up in the BrowserFleet API. Whoever runs it must set the identity provider there.",
  api: "The BrowserFleet API could not handle the login. Please try again in a minute.",
} as const;

export type LoginProblem = keyof typeof LOGIN_PROBLEMS;

export function isLoginProblem(value: unknown): value is LoginProblem {
  return typeof value === "string" && Object.hasOwn(LOGIN_PROBLEMS, value);
}

export const LOGIN_NOTICES = {
  logged_out:
    "You are logged out of BrowserFleet. You may still be signed in at your identity provider: on a shared computer, sign out there too.",
  logged_out_here:
    "You are logged out in this browser, but the BrowserFleet API did not confirm it. The session ends there by itself after a time without use.",
} as const;

export type LoginNotice = keyof typeof LOGIN_NOTICES;

export function isLoginNotice(value: unknown): value is LoginNotice {
  return typeof value === "string" && Object.hasOwn(LOGIN_NOTICES, value);
}

type LoginPathOptions = { next?: string; problem?: LoginProblem; notice?: LoginNotice; ref?: string };

/** The path of the login page. `next` is left out when it is the overview. */
export function loginPath({ next, problem, notice, ref }: LoginPathOptions = {}): string {
  const query = new URLSearchParams();
  if (problem) query.set("problem", problem);
  if (notice) query.set("notice", notice);
  if (isRequestId(ref)) query.set("ref", ref);
  if (next && next !== "/") query.set("next", next);
  return query.size > 0 ? `/login?${query}` : "/login";
}
