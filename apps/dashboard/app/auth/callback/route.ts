import type { NextRequest } from "next/server";
import {
  ATTEMPT_SECONDS,
  cookieFlags,
  cookieNames,
  isSessionToken,
  loginPath,
  sameState,
  unpackAttempt,
  type LoginAttempt,
  type LoginProblem,
} from "../../lib/login";
import { loginOr404, removeCookie, sendTo } from "../../lib/replies";
import { completeLogin, endSession } from "../../lib/session";

/** The value of a parameter that is there exactly once. Twice is never the provider's doing. */
function single(params: URLSearchParams, name: string): string | null {
  const values = params.getAll(name);
  return values.length === 1 ? values[0] : null;
}

type Outcome = { token: string } | { problem: LoginProblem; ref?: string; subject?: string };

async function finish(attempt: LoginAttempt, params: URLSearchParams): Promise<Outcome> {
  if (params.has("error")) return { problem: single(params, "error") === "access_denied" ? "cancelled" : "failed" };
  const code = single(params, "code");
  if (!code || params.getAll("iss").length > 1) return { problem: "failed" };
  const done = await completeLogin(attempt, { code, iss: params.get("iss") });
  return done.ok ? { token: done.data } : done;
}

/**
 * The provider sends the browser back here. This is a GET from another site, so no Origin can be checked: what
 * protects it is the state, which only the browser that began the login holds.
 */
export async function GET(request: NextRequest) {
  const login = loginOr404();
  if ("answer" in login) return login.answer;
  const { mode } = login;
  const names = cookieNames(mode.secure);
  const params = request.nextUrl.searchParams;
  const attempt = unpackAttempt(request.cookies.get(names.attempt)?.value);
  const state = single(params, "state");
  // The cookie stays: a login begun in another tab may still need it, and a foreign link must not end it.
  if (attempt === null || state === null || !sameState(state, attempt.state)) {
    return sendTo(mode, loginPath({ problem: "restart" }));
  }

  const outcome = await finish(attempt, params);
  if ("problem" in outcome) {
    const { problem, ref, subject } = outcome;
    const response = sendTo(mode, loginPath({ next: attempt.next, problem, ref }));
    removeCookie(response, mode, names.attempt);
    // In a cookie, not in the address: it is a personal detail, and a link could show any text as one.
    if (subject) response.cookies.set(names.refused, subject, { ...cookieFlags(mode.secure), maxAge: ATTEMPT_SECONDS });
    return response;
  }

  // Choosing another tenant is a login too. The session it replaces would live on with nobody holding it.
  const former = request.cookies.get(names.session)?.value;
  if (isSessionToken(former) && former !== outcome.token) await endSession(former);
  const response = sendTo(mode, attempt.next);
  removeCookie(response, mode, names.attempt);
  // No end date: the browser forgets it when it is closed, and the API decides when the session is over.
  response.cookies.set(names.session, outcome.token, cookieFlags(mode.secure));
  return response;
}
