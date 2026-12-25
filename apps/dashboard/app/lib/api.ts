import "server-only";
import { connection } from "next/server";
import { sendsKeyInClear } from "./api-address";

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
};

export type ApiResult<T> = { ok: true; data: T } | { ok: false; problem: Problem };

const DEFAULT_API_URL = "http://127.0.0.1:8000";
const TIMEOUT_MS = 5_000;
const SAFE_TOKEN = /^[A-Za-z0-9_.:-]{1,64}$/;

function safeToken(value: unknown): string | undefined {
  return typeof value === "string" && SAFE_TOKEN.test(value) ? value : undefined;
}

/** Only the Workflows pages need workflow:read; a key without it still works everywhere else. */
function forbiddenMessage(path: string): string {
  return path.startsWith("/api/v1/workflows")
    ? "This page needs the workflow:read scope, which the dashboard key does not have."
    : "The dashboard key needs the job:read and worker:read scopes.";
}

function fail<T>(problem: Problem): ApiResult<T> {
  return { ok: false, problem };
}

/**
 * GET one API path with the server-side key. Never throws, and never puts the
 * key, a stack trace or an error cause into the result.
 *
 * `connection()` runs first so that nothing here (including the environment
 * read) happens at build time: every page that calls this renders per request.
 */
export async function apiGet<T>(
  path: string,
  params: Record<string, string | number | undefined> = {},
  parse: (value: unknown) => T | undefined,
): Promise<ApiResult<T>> {
  await connection();

  const key = process.env.BROWSERFLEET_DASHBOARD_API_KEY?.trim();
  const baseUrl = (process.env.BROWSERFLEET_DASHBOARD_API_URL?.trim() || DEFAULT_API_URL).replace(/\/+$/, "");
  if (!key) {
    return fail({
      kind: "config",
      message:
        "The dashboard has no API key. Set BROWSERFLEET_DASHBOARD_API_KEY to a key with only the job:read, worker:read and workflow:read scopes, then restart the dashboard.",
    });
  }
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
          "BROWSERFLEET_DASHBOARD_API_URL uses http:// to a host that is not this machine, which would send the API key unencrypted. Use https://.",
      });
    }
    origin = parsed.origin;
  } catch {
    return fail({ kind: "config", message: "BROWSERFLEET_DASHBOARD_API_URL is not a valid URL." });
  }

  const query = new URLSearchParams();
  for (const [name, value] of Object.entries(params)) {
    if (value !== undefined) query.set(name, String(value));
  }
  const suffix = query.size > 0 ? `?${query.toString()}` : "";

  let response: Response;
  try {
    response = await fetch(`${baseUrl}${path}${suffix}`, {
      method: "GET",
      headers: { Authorization: `Bearer ${key}`, Accept: "application/json" },
      cache: "no-store",
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
  } catch {
    return fail({ kind: "unreachable", message: `Cannot reach the API at ${origin}. Check that it is running.` });
  }

  const headerRequestId = safeToken(response.headers.get("X-Request-ID"));
  let body: unknown;
  try {
    body = await response.json();
  } catch {
    body = undefined;
  }

  if (!response.ok) {
    const envelope = (body as { error?: { code?: unknown } } | undefined)?.error;
    const code = safeToken(envelope?.code);
    const base = { code, requestId: headerRequestId };
    if (response.status === 401) {
      return fail({ kind: "unauthorized", message: "The API rejected the dashboard key. It is invalid, revoked or its tenant is not active.", ...base });
    }
    if (response.status === 403) {
      return fail({ kind: "forbidden", message: forbiddenMessage(path), ...base });
    }
    if (response.status === 404) {
      return fail({ kind: "not_found", message: "Not found.", ...base });
    }
    return fail({ kind: "server", message: `The API returned an error (HTTP ${response.status}).`, ...base });
  }

  // `parse` builds a new object from the displayed fields only; the raw body is not passed on.
  const data = parse(body);
  if (data === undefined) {
    return fail({ kind: "invalid", message: "The API did not return a valid response.", requestId: headerRequestId });
  }
  return { ok: true, data };
}
