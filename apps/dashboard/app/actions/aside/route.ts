import type { NextRequest } from "next/server";
import { ASIDE_COOKIE, ASIDE_MAX_BYTES, ASIDE_SECONDS, addAside, isAsideKey, isFromHere } from "../../lib/aside";
import { isFromElsewhere } from "../../lib/files";
import { loginMode } from "../../lib/hosts";
import { refuseForeignOrigin } from "../../lib/origin";
import { overviewPath, parseWindow } from "../../lib/overview";
import { plain } from "../../lib/replies";
import { parseSpan } from "../../lib/timeline";

/**
 * Sets one entry of "Needs you" aside in this browser, or brings all of them back. Nothing is sent to the API, and the
 * cookie holds only which entry it was. A plain form sends it, so that it works without JavaScript.
 */
export async function POST(request: NextRequest) {
  const mode = loginMode(process.env);
  if (mode.kind === "misconfigured") return plain(500, mode.message);
  const { headers } = request;
  const origin = headers.get("origin");
  if (mode.kind === "oidc") {
    const refused = refuseForeignOrigin(headers, mode.origin);
    if (refused) return refused;
  } else if (!isFromHere(origin, headers.get("host"), process.env.BROWSERFLEET_DASHBOARD_URL)) {
    return plain(403, "This was not sent by the dashboard.");
  }
  if (isFromElsewhere(headers.get("sec-fetch-site"))) return plain(403, "This was not sent by the dashboard.");
  if (headers.get("content-type")?.split(";")[0].trim().toLowerCase() !== "application/x-www-form-urlencoded") {
    return plain(415, "Only the dashboard's form is taken here.");
  }

  const form = await readForm(request);
  const key = form?.get("key");
  const back = form?.get("back") === "all";
  if (!form || (!back && !isAsideKey(key))) return plain(400, "This request cannot be read.");
  const value = back ? "" : addAside(request.cookies.get(ASIDE_COOKIE)?.value, key as string);
  const flags = [
    `Max-Age=${back ? 0 : ASIDE_SECONDS}`,
    "Path=/",
    "HttpOnly",
    "SameSite=Lax",
    ...(origin?.startsWith("https:") ? ["Secure"] : []),
  ];
  return new Response(null, {
    status: 303,
    headers: {
      // Always the overview; the two choices in the query come from closed lists.
      Location: overviewPath({ ended: parseWindow(form.get("ended") ?? undefined), span: parseSpan(form.get("span") ?? undefined) }),
      "Set-Cookie": [`${ASIDE_COOKIE}=${value}`, ...flags].join("; "),
      "Cache-Control": "no-store",
    },
  });
}

/** The form, or undefined when it is too long. */
async function readForm(request: NextRequest): Promise<URLSearchParams | undefined> {
  const chunks: Uint8Array[] = [];
  let size = 0;
  const reader = request.body?.getReader();
  while (reader) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > ASIDE_MAX_BYTES) {
      await reader.cancel();
      return undefined;
    }
    chunks.push(value);
  }
  return new URLSearchParams(Buffer.concat(chunks).toString("utf8"));
}
