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

const CERTIFICATE_CODES = new Set([
  "DEPTH_ZERO_SELF_SIGNED_CERT",
  "SELF_SIGNED_CERT_IN_CHAIN",
  "UNABLE_TO_VERIFY_LEAF_SIGNATURE",
  "UNABLE_TO_GET_ISSUER_CERT_LOCALLY",
  "CERT_NOT_YET_VALID",
  "CERT_HAS_EXPIRED",
  "ERR_TLS_CERT_ALTNAME_INVALID",
]);

/** Whether `fetch` failed because Node did not accept the server's certificate. Node puts the reason in `cause`. */
export function untrustedCertificate(error: unknown): boolean {
  const code = (error as { cause?: { code?: unknown } } | null)?.cause?.code;
  return typeof code === "string" && CERTIFICATE_CODES.has(code);
}
