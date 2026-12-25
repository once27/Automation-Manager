import { NextResponse, type NextRequest } from "next/server";
import { hostRefusal } from "./app/lib/hosts";

// Runs before every page, file and action. There is deliberately no `matcher`: a path left out of it would be
// answered to any website.
export function proxy(request: NextRequest) {
  // `request.url` and `request.nextUrl` hold the address the server was started with, not the one that was
  // asked for, so only the header will do. X-Forwarded-Host is not read: any caller can set it.
  const refusal = hostRefusal(request.headers.get("host"), process.env.BROWSERFLEET_DASHBOARD_URL);
  if (refusal === null) return NextResponse.next();
  return new NextResponse(`${refusal}\n`, {
    status: 421,
    headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store" },
  });
}
