// "Set aside": what somebody has put out of sight on the overview, kept in a cookie of that browser and nowhere else.
// Nothing of this dashboard is imported, so tests can load this file directly.
import { createHash } from "node:crypto";

export const ASIDE_COOKIE = "bf_aside";
export const ASIDE_SECONDS = 30 * 86_400;
/** The newest are kept. With the longest key this stays under the 4 KB a browser takes. */
export const ASIDE_MOST = 40;
/** Of the form. */
export const ASIDE_MAX_BYTES = 1024;

/** One trouble. `w`: a quiet worker, `e`: one with an error, `o`: none is online, `f`: failures, `t`: only
 * time-outs, `s`: a saved login. Queued jobs that no worker can run, by their reason: `n`: none is connected, `c`: none
 * fits, `a`: none has the workflow, `m`: nor its registered code, `k`: nor its secrets, `r`: the requirements cannot be
 * used, `d`: the workflow is turned off. */
export type Trouble = {
  kind: "w" | "e" | "o" | "f" | "t" | "s" | "n" | "c" | "a" | "m" | "k" | "r" | "d";
  /** The worker or the login. For a trouble of the whole tenant its mark (`tenantMark`), or nothing if that is not known. */
  id: string;
  /** When it began, or the full hour (since 1970) for a trouble without a time of its own. */
  since: number | null;
  /** How many jobs it is about, where that is a measure of it and known. */
  size: number | null;
};

// What kind of trouble, whose, when it began and how large it was, the numbers in base 36.
const KEY = /^[a-z]\.(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{12})\.[0-9a-z]{1,10}\.[0-9a-z]{0,7}$/;

export function isAsideKey(value: unknown): value is string {
  return typeof value === "string" && KEY.test(value);
}

/**
 * A short name for the tenant, made of an id that only one tenant has, such as that of its first worker. The API does not
 * tell this page the tenant's own id, and names of tenants are not unique. Null when no such id is known.
 */
export function tenantMark(ids: ReadonlyArray<string | null | undefined>): string | null {
  const id = ids.find((one) => typeof one === "string" && one !== "");
  return id ? createHash("sha256").update(id.toLowerCase()).digest("hex").slice(0, 12) : null;
}

const base36 = (value: number | null) => (value === null || value < 0 ? "" : Math.floor(value).toString(36));

/** What a trouble is set aside as. Null when it cannot be named: then it cannot be hidden. */
export function asideKey({ kind, id, since, size }: Trouble): string | null {
  const key = `${kind}.${id.toLowerCase()}.${base36(since)}.${base36(size)}`;
  return isAsideKey(key) ? key : null;
}

/** Clearly worse than when it was set aside: at least twice as many jobs, and at least three more. */
const isWorse = (now: number, then: number) => now >= then * 2 && now >= then + 3;

/**
 * Whether a trouble is hidden: the same one was set aside, and it is not clearly worse now. One whose size is known only
 * now, or no longer, counts as worse.
 */
export function isAside(keys: ReadonlyArray<string>, trouble: Trouble): boolean {
  const key = asideKey(trouble);
  if (key === null) return false;
  const name = key.slice(0, key.lastIndexOf(".") + 1);
  return keys.some((kept) => {
    if (!kept.startsWith(name)) return false;
    const then = kept.slice(name.length);
    if (trouble.size === null || then === "") return trouble.size === null && then === "";
    return !isWorse(trouble.size, Number.parseInt(then, 36));
  });
}

/** The keys in the cookie; whatever else is in it is left out. */
export function readAside(cookie: string | undefined): string[] {
  if (cookie === undefined || cookie.length > 4096) return [];
  return [...new Set(cookie.split("~").filter(isAsideKey))].slice(-ASIDE_MOST);
}

export function addAside(cookie: string | undefined, key: string): string {
  return [...readAside(cookie).filter((kept) => kept !== key), key].slice(-ASIDE_MOST).join("~");
}

/**
 * Whether a page of this dashboard sent the form, when there is no login and so no address to compare with: the
 * browser's `Origin` has to be the host that was asked, which proxy.ts has checked. Behind a proxy that changes the
 * host, `configured` (BROWSERFLEET_DASHBOARD_URL) is the address.
 */
export function isFromHere(origin: string | null, host: string | null, configured: string | undefined): boolean {
  if (origin === null || !/^https?:\/\//.test(origin) || !URL.canParse(origin)) return false;
  const from = new URL(origin);
  if (from.origin !== origin) return false;
  const setting = configured?.trim();
  if (setting && URL.canParse(setting) && new URL(setting).origin === origin) return true;
  const asked = host === null ? "" : `${from.protocol}//${host}`;
  return URL.canParse(asked) && new URL(asked).origin === origin;
}
