// The Origin check. Everything on the dashboard that changes something is a POST that goes through it.
// No runtime imports, so tests can load this file directly.

/**
 * Whether a page of the dashboard itself sent this request. Browsers put `Origin` on every POST, so one without
 * it, or with "null", is refused as well. (Next's own check for Server Actions lets a missing one through.)
 * `own` is the origin in BROWSERFLEET_DASHBOARD_URL, never a header.
 */
export function isOwnOrigin(header: string | null, own: string): boolean {
  return header !== null && header === own;
}

/** The answer to a request that fails the check, or null if it passes. */
export function refuseForeignOrigin(headers: Headers, own: string): Response | null {
  if (isOwnOrigin(headers.get("origin"), own)) return null;
  return new Response(`This was not sent by the dashboard at ${own}. Open that address and try again.\n`, {
    status: 403,
    headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store" },
  });
}
