import "server-only";
import { connection } from "next/server";
import { cookies, headers } from "next/headers";
import { NO_PEOPLE_YET } from "./actions";
import { callApi, fail, type ApiResult, type Problem } from "./api-call";
import { loginMode } from "./hosts";
import { PATH_HEADER, cookieNames, isSessionToken, localPath, loginPath } from "./login";

// The pages' way to the API. This is the only file that reads the dashboard's key, and it only ever sends a GET.

export type { ApiResult, Problem };

/** Only the Workflows pages need workflow:read, and the Sessions pages session:read; a key without it still works everywhere else. */
function forbiddenMessage(path: string): string {
  if (path.startsWith("/api/v1/workflows")) return "This page needs the workflow:read scope, which the dashboard key does not have.";
  if (path.startsWith("/api/v1/sessions")) return "This page needs the session:read scope, which the dashboard key does not have.";
  return "The dashboard key needs the job:read and worker:read scopes.";
}

type Credential = { bearer: string; person: boolean };

/** What this request may use: the key, or the session of the person who sent it. Never the one instead of the other. */
async function credential(): Promise<ApiResult<Credential>> {
  const mode = loginMode(process.env);
  if (mode.kind === "misconfigured") return fail({ kind: "config", message: mode.message });
  if (mode.kind === "oidc") {
    const token = (await cookies()).get(cookieNames(mode.secure).session)?.value;
    return isSessionToken(token) ? { ok: true, data: { bearer: token, person: true } } : fail(await sessionEnded());
  }
  const key = process.env.BROWSERFLEET_DASHBOARD_API_KEY?.trim();
  if (!key) {
    return fail({
      kind: "config",
      message:
        "The dashboard has no API key. Set BROWSERFLEET_DASHBOARD_API_KEY to a key with only the job:read, worker:read and workflow:read scopes, then restart the dashboard.",
    });
  }
  return { ok: true, data: { bearer: key, person: false } };
}

/** The page stays where it is and offers a link: a redirect from a page that refreshes itself could go in a circle. */
async function sessionEnded(): Promise<Problem> {
  return {
    kind: "unauthorized",
    message: "Your session has ended. Log in again to go on.",
    loginHref: loginPath({ next: localPath((await headers()).get(PATH_HEADER)) }),
  };
}

/**
 * GET one API path with the server-side key, or with the person's session when login is on.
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
  const found = await credential();
  if (!found.ok) return found;
  const { bearer, person } = found.data;

  const query = new URLSearchParams();
  for (const [name, value] of Object.entries(params)) {
    if (value !== undefined) query.set(name, String(value));
  }
  const suffix = query.size > 0 ? `?${query.toString()}` : "";

  const answer = await callApi(`${path}${suffix}`, { method: "GET", bearer });
  if (!answer.ok) return answer;
  const { status, body, code, etag, requestId } = answer.data;

  if (status < 200 || status > 299) {
    const base = { code, requestId };
    if (status === 401) {
      return fail({
        kind: "unauthorized",
        message: "The API rejected the dashboard key. It is invalid, revoked or its tenant is not active.",
        ...(person ? await sessionEnded() : {}),
        ...base,
      });
    }
    if (status === 403) {
      const refused =
        code === NO_PEOPLE_YET
          ? "This BrowserFleet API does not show this to people who log in yet, only to API keys. Upgrade it, or use the command line."
          : "Your role does not allow this page.";
      return fail({ kind: "forbidden", message: person ? refused : forbiddenMessage(path), ...base });
    }
    if (status === 404) {
      return fail({ kind: "not_found", message: "Not found.", ...base });
    }
    return fail({ kind: "server", message: `The API returned an error (HTTP ${status}).`, ...base });
  }

  // `parse` builds a new object from the displayed fields only; the raw body is not passed on.
  const data = parse(body);
  if (data === undefined) {
    return fail({ kind: "invalid", message: "The API did not return a valid response.", requestId });
  }
  return { ok: true, data, etag };
}
