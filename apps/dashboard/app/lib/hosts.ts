// The dashboard's own address: which names in the `Host` header it answers to, and whether people log in there.
// No runtime imports, so tests can load this file directly.
//
// Without the Host check, any website could read the dashboard through the visitor's browser: it points its own name at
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

/** BROWSERFLEET_DASHBOARD_URL, or null if the value is not the address of a dashboard. */
function dashboardUrl(configured: string): URL | null {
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
  return normalize(url.host) === null ? null : url;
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
    const url = dashboardUrl(setting);
    if (url === null) {
      return "BROWSERFLEET_DASHBOARD_URL is not a usable address, so the dashboard answers only on this machine. Use the form https://fleet.example, without a path, then restart the dashboard.";
    }
    if (host === normalize(url.host)) return null;
  }
  return "The dashboard does not answer to this host name. If it should, set BROWSERFLEET_DASHBOARD_URL to the address people open, then restart the dashboard.";
}

/**
 * How the dashboard gets at the API. `key`: with one key for everybody, as always. `oidc`: with the session of
 * the person who logged in; `origin` is where the browser is. Anything unclear is `misconfigured`, and then no
 * data is shown: the dashboard never falls back from login to the open mode.
 */
export type LoginMode =
  | { kind: "key" }
  | { kind: "oidc"; origin: string; secure: boolean }
  | { kind: "misconfigured"; message: string };

/** The mode, from the environment. No message repeats a value. */
export function loginMode(env: Record<string, string | undefined>): LoginMode {
  const wrong = (message: string): LoginMode => ({ kind: "misconfigured", message });
  const auth = env.BROWSERFLEET_DASHBOARD_AUTH?.trim();
  if (!auth || auth === "key") return { kind: "key" };
  if (auth !== "oidc") {
    return wrong("BROWSERFLEET_DASHBOARD_AUTH must be key or oidc. Correct it, then restart the dashboard.");
  }
  if (env.BROWSERFLEET_DASHBOARD_API_KEY?.trim()) {
    return wrong(
      "BROWSERFLEET_DASHBOARD_AUTH is oidc, so everybody uses their own login, but BROWSERFLEET_DASHBOARD_API_KEY is set too. Remove the key, then restart the dashboard.",
    );
  }
  const setting = env.BROWSERFLEET_DASHBOARD_URL?.trim();
  if (!setting) {
    return wrong(
      "BROWSERFLEET_DASHBOARD_AUTH is oidc, so BROWSERFLEET_DASHBOARD_URL is needed too: the address people open the dashboard at, the same as in the API. Set it, then restart the dashboard.",
    );
  }
  const url = dashboardUrl(setting);
  if (url === null) {
    return wrong(
      "BROWSERFLEET_DASHBOARD_URL is not a usable address. Use the form https://fleet.example, without a path, then restart the dashboard.",
    );
  }
  const secure = url.protocol === "https:";
  if (!secure && !isThisMachine(url.hostname)) {
    return wrong(
      "BROWSERFLEET_DASHBOARD_URL uses http:// for a host that is not this machine, which would send logins unencrypted. Use https://, then restart the dashboard.",
    );
  }
  return { kind: "oidc", origin: url.origin, secure };
}
