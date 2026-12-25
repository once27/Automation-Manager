/**
 * Whether this address would send the key unencrypted over a network: plain
 * http to anything but this machine. The same rule as the SDK's `base_url`.
 *
 * It relies on `new URL()` having normalized the host: lower case, any spelling
 * of an IPv4 address as a.b.c.d, and IPv6 shortened and in brackets. Names that
 * only might mean this machine ("localhost.", "x.localhost") do not count.
 */
export function sendsKeyInClear(url: URL): boolean {
  if (url.protocol === "https:") return false;
  const host = url.hostname;
  return !(host === "localhost" || host === "[::1]" || /^127\.\d+\.\d+\.\d+$/.test(host));
}
