import type { NextRequest } from "next/server";
import { cookieNames, isSessionToken, loginPath } from "../../lib/login";
import { refuseForeignOrigin } from "../../lib/origin";
import { loginOr404, removeCookie, sendTo } from "../../lib/replies";
import { endSession } from "../../lib/session";

/** End the session in the API, then forget it here. The cookie goes in any case, and the page says what happened. */
export async function POST(request: NextRequest) {
  const login = loginOr404();
  if ("answer" in login) return login.answer;
  const { mode } = login;
  const refused = refuseForeignOrigin(request.headers, mode.origin);
  if (refused) return refused;

  const names = cookieNames(mode.secure);
  const token = request.cookies.get(names.session)?.value;
  const ended = !isSessionToken(token) || (await endSession(token));
  const response = sendTo(mode, loginPath({ notice: ended ? "logged_out" : "logged_out_here" }));
  for (const name of Object.values(names)) removeCookie(response, mode, name);
  return response;
}
