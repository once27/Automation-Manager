import { NextResponse, type NextRequest } from "next/server";
import { hostRefusal, loginMode } from "./app/lib/hosts";
import { PATH_HEADER, cookieNames, isSessionToken, localPath, loginPath } from "./app/lib/login";

// Runs before every page, file and action. There is deliberately no `matcher`: a path left out of it would be
// answered to any website.
export function proxy(request: NextRequest) {
  // `request.url` and `request.nextUrl` hold the address the server was started with, not the one that was
  // asked for, so only the header will do. X-Forwarded-Host is not read: any caller can set it.
  const refusal = hostRefusal(request.headers.get("host"), process.env.BROWSERFLEET_DASHBOARD_URL);
  if (refusal === null) return towardsLogin(request);
  return new NextResponse(`${refusal}\n`, {
    status: 421,
    headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store" },
  });
}

/**
 * When login is on, sends somebody without a session to the login page. This is a convenience, not the protection:
 * the API checks the session on every call. Only a page the browser opens is redirected (Sec-Fetch-Dest is
 * "document", or missing in old browsers and tools). The page's own refresh is not, so that an open page says that
 * the session has ended instead of disappearing.
 */
function towardsLogin(request: NextRequest): NextResponse {
  const mode = loginMode(process.env);
  if (mode.kind !== "oidc") return NextResponse.next();
  const { pathname, search } = request.nextUrl;
  const next = localPath(`${pathname}${search}`);
  const open = /^\/(?:login|auth|_next)(?:\/|$)/.test(pathname);
  const page = (request.headers.get("sec-fetch-dest") ?? "document") === "document";
  const reads = request.method === "GET" || request.method === "HEAD";
  if (!open && page && reads && !isSessionToken(request.cookies.get(cookieNames(mode.secure).session)?.value)) {
    return NextResponse.redirect(`${mode.origin}${loginPath({ next })}`, { headers: { "Cache-Control": "no-store" } });
  }
  const headers = new Headers(request.headers);
  headers.set(PATH_HEADER, next); // always, so that nobody else can set it
  return NextResponse.next({ request: { headers } });
}
