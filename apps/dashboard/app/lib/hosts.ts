// Which names in the `Host` header this dashboard answers to. No runtime imports, so tests can load this file
// directly.
//
// Without this, any website could read the dashboard through the visitor's browser: it points its own name at
// 127.0.0.1 after the page has loaded (DNS rebinding), and the browser then treats the dashboard as part of
// that site. The browser still sends the site's name as `Host`, so the name gives it away.
//
// Ports are not compared: a rebound name is always a foreign name, and proxies add or drop the port.

const HOST = /^(?:\[[0-9a-f:.]+\]|[a-z0-9._-]+)(?::[0-9]*)?$/i;

/** One spelling for each host: lower case, IP addresses in their short form, no port, no trailing dot. */
function normalize(host: string): string | null {
  // The pattern keeps out "@", "/", "?" and "#", which would make URL read another part as the host.
  if (!HOST.test(host)) return null;
  try {
    return new URL(`http://${host}`).hostname.replace(/\.$/, "") || null;
  } catch {
    return null;
  }
}

/** This machine: localhost, 127.x.x.x or [::1]. Not "x.localhost" or 0.0.0.0. */
function isThisMachine(host: string): boolean {
  return host === "localhost" || host === "[::1]" || /^127\.\d+\.\d+\.\d+$/.test(host);
}

/** The host in BROWSERFLEET_DASHBOARD_URL, or null if the value is not the address of a dashboard. */
function publicHost(configured: string): string | null {
  // The raw text is checked too: a bare "?" or "#" parses to nothing.
  if (/[?#]/.test(configured)) return null;
  let url: URL;
  try {
    url = new URL(configured);
  } catch {
    return null;
  }
  if (url.protocol !== "https:" && url.protocol !== "http:") return null;
  if (url.username !== "" || url.password !== "" || url.pathname !== "/") return null;
  return normalize(url.host);
}

/**
 * Why a request with this `Host` header is refused, or null if it is answered. `configured` is
 * BROWSERFLEET_DASHBOARD_URL. A value that cannot be used allows nothing, and neither it nor the header is
 * ever repeated in the text.
 */
export function hostRefusal(header: string | null, configured: string | undefined): string | null {
  const host = header === null ? null : normalize(header);
  if (host !== null && isThisMachine(host)) return null;
  const setting = configured?.trim();
  if (setting) {
    const allowed = publicHost(setting);
    if (allowed === null) {
      return "BROWSERFLEET_DASHBOARD_URL is not a usable address, so the dashboard answers only on this machine. Use the form https://fleet.example, without a path, then restart the dashboard.";
    }
    if (host === allowed) return null;
  }
  return "The dashboard does not answer to this host name. If it should, set BROWSERFLEET_DASHBOARD_URL to the address people open, then restart the dashboard.";
}
