import "server-only";
import { NextResponse } from "next/server";
import { loginMode, type LoginMode } from "./hosts";
import { cookieFlags } from "./login";

type Oidc = Extract<LoginMode, { kind: "oidc" }>;

export function plain(status: number, message: string): Response {
  return new Response(`${message}\n`, {
    status,
    headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store" },
  });
}

/** Login's settings, or the answer of a dashboard that has no login. */
export function loginOr404(): { mode: Oidc } | { answer: Response } {
  const mode = loginMode(process.env);
  if (mode.kind === "oidc") return { mode };
  return { answer: mode.kind === "key" ? plain(404, "Not found.") : plain(500, mode.message) };
}

/** Send the browser on with a GET. `to` is a path of the dashboard, or the provider's address from the API. */
export function sendTo(mode: Oidc, to: string): NextResponse {
  const address = to.startsWith("/") ? `${mode.origin}${to}` : to;
  return NextResponse.redirect(address, { status: 303, headers: { "Cache-Control": "no-store" } });
}

export function removeCookie(response: NextResponse, mode: Oidc, name: string): void {
  response.cookies.set(name, "", { ...cookieFlags(mode.secure), maxAge: 0 });
}
