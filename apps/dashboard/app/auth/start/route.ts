import type { NextRequest } from "next/server";
import { ATTEMPT_SECONDS, cookieFlags, cookieNames, isTenantSlug, localPath, loginPath, packAttempt } from "../../lib/login";
import { refuseForeignOrigin } from "../../lib/origin";
import { loginOr404, removeCookie, sendTo } from "../../lib/replies";
import { startLogin } from "../../lib/session";

/**
 * Begin a login: keep its three secrets in this browser for ten minutes and go to the provider. Both wishes, the
 * page to return to and the tenant, are in the address, so the body is never read.
 */
export async function POST(request: NextRequest) {
  const login = loginOr404();
  if ("answer" in login) return login.answer;
  const { mode } = login;
  const refused = refuseForeignOrigin(request.headers, mode.origin);
  if (refused) return refused;

  const next = localPath(request.nextUrl.searchParams.get("next"));
  const wish = request.nextUrl.searchParams.get("tenant");
  const started = await startLogin();
  if (!started.ok) return sendTo(mode, loginPath({ next, problem: started.problem, ref: started.ref }));

  const { authorization_url, state, nonce, code_verifier } = started.data;
  const names = cookieNames(mode.secure);
  const response = sendTo(mode, authorization_url);
  const attempt = packAttempt({ state, nonce, code_verifier, next, tenant: isTenantSlug(wish) ? wish : null });
  response.cookies.set(names.attempt, attempt, { ...cookieFlags(mode.secure), maxAge: ATTEMPT_SECONDS });
  removeCookie(response, mode, names.refused);
  return response;
}
