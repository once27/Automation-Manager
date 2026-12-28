import "server-only";
import { sendsKeyInClear, untrustedCertificate } from "./api-address";
import { loginMode } from "./hosts";

// How the dashboard's server talks to the API. It knows no key: the caller says what to send.

export type ProblemKind =
  | "config"
  | "unreachable"
  | "unauthorized"
  | "forbidden"
  | "not_found"
  | "server"
  | "invalid";

export type Problem = {
  kind: ProblemKind;
  message: string;
  code?: string;
  requestId?: string;
  /** The way back in, when the person's session has ended. */
  loginHref?: string;
};

/** `etag`: the version of what was read, where the API gives one. */
export type ApiResult<T> = { ok: true; data: T; etag?: string } | { ok: false; problem: Problem };

const DEFAULT_API_URL = "http://127.0.0.1:8000";
const TIMEOUT_MS = 5_000;
const SAFE_TOKEN = /^[A-Za-z0-9_.:-]{1,64}$/;
// Only a strong ETag can be sent back in If-Match; the API takes no weak one (W/"...").
const STRONG_ETAG = /^"[\x21\x23-\x7e]{1,200}"$/;

function safeToken(value: unknown): string | undefined {
  return typeof value === "string" && SAFE_TOKEN.test(value) ? value : undefined;
}

export function fail(problem: Problem): { ok: false; problem: Problem } {
  return { ok: false, problem };
}

type Address = { baseUrl: string; origin: string };

/** Where the API is, or why the setting cannot be used. */
export function apiAddress(): ApiResult<Address> {
  const baseUrl = (process.env.BROWSERFLEET_DASHBOARD_API_URL?.trim() || DEFAULT_API_URL).replace(/\/+$/, "");
  // The URL is shown to the reader when the API is unreachable, so it must
  // carry no credentials. Only its origin is ever displayed, and a value that
  // cannot be parsed, has userinfo, a query or a fragment is never echoed.
  let origin: string;
  try {
    const parsed = new URL(baseUrl);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return fail({
        kind: "config",
        message: "BROWSERFLEET_DASHBOARD_API_URL must start with http:// or https://.",
      });
    }
    if (parsed.username !== "" || parsed.password !== "") {
      return fail({
        kind: "config",
        message: "BROWSERFLEET_DASHBOARD_API_URL must not contain credentials (user:password@).",
      });
    }
    // The raw text is checked too: a bare "?" or "#" parses to an empty search/hash
    // but would still break the request URL built below.
    if (parsed.search !== "" || parsed.hash !== "" || /[?#]/.test(baseUrl)) {
      return fail({
        kind: "config",
        message: "BROWSERFLEET_DASHBOARD_API_URL must not contain a query string or a fragment.",
      });
    }
    if (sendsKeyInClear(parsed)) {
      return fail({
        kind: "config",
        message:
          `BROWSERFLEET_DASHBOARD_API_URL uses http:// to a host that is not this machine, which would send ${loginMode(process.env).kind === "key" ? "the API key" : "logins"} unencrypted. Use https://.`,
      });
    }
    origin = parsed.origin;
  } catch {
    return fail({ kind: "config", message: "BROWSERFLEET_DASHBOARD_API_URL is not a valid URL." });
  }
  return { ok: true, data: { baseUrl, origin } };
}

type Call = {
  method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  /** The key or the session. Left out for the two calls that make a session. */
  bearer?: string;
  body?: Record<string, unknown>;
  /** The strong ETag of what the change was decided on. The API refuses it with 412 if that is no longer so. */
  ifMatch?: string;
  redirect?: RequestRedirect;
  timeoutMs?: number;
};

export type ApiAnswer = { status: number; body: unknown; code?: string; etag?: string; requestId?: string };

/**
 * One call to the API: whatever it answered, or why there is no answer. Never throws, and never puts the bearer,
 * a stack trace or an error cause into the result.
 */
export async function callApi(path: string, call: Call): Promise<ApiResult<ApiAnswer>> {
  const address = apiAddress();
  if (!address.ok) return address;
  const { baseUrl, origin } = address.data;
  let response: Response;
  try {
    response = await fetch(`${baseUrl}${path}`, {
      method: call.method,
      headers: {
        ...(call.bearer === undefined ? {} : { Authorization: `Bearer ${call.bearer}` }),
        ...(call.body === undefined ? {} : { "Content-Type": "application/json" }),
        ...(call.ifMatch === undefined ? {} : { "If-Match": call.ifMatch }),
        Accept: "application/json",
      },
      body: call.body === undefined ? undefined : JSON.stringify(call.body),
      cache: "no-store",
      redirect: call.redirect,
      signal: AbortSignal.timeout(call.timeoutMs ?? TIMEOUT_MS),
    });
  } catch (error) {
    if (untrustedCertificate(error)) {
      return fail({
        kind: "unreachable",
        message:
          `The API at ${origin} answered, but its certificate is not trusted, has ended or is for another name. ` +
          "For a certificate of your own, start the dashboard with NODE_EXTRA_CA_CERTS set to its file.",
      });
    }
    return fail({ kind: "unreachable", message: `Cannot reach the API at ${origin}. Check that it is running.` });
  }
  let body: unknown;
  try {
    body = await response.json();
  } catch {
    body = undefined;
  }
  const etag = response.headers.get("ETag");
  return {
    ok: true,
    data: {
      status: response.status,
      body,
      code: safeToken((body as { error?: { code?: unknown } } | undefined)?.error?.code),
      etag: etag !== null && STRONG_ETAG.test(etag) ? etag : undefined,
      requestId: safeToken(response.headers.get("X-Request-ID")),
    },
  };
}
