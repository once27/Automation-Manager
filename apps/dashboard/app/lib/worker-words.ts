// What a worker reports, in plain words. No runtime imports, so tests can load this file directly.
//
// A worker sends free JSON, so its text is untrusted. Everything here returns text for the page's content, never
// for a class name, an attribute or a link, and whatever is not understood is listed as it was sent.

import type { Placement, WorkerDetail } from "./types";

type Heard = { text: string; valid: boolean };

/**
 * Whether it can take a job now, as a headline, and a sentence on why. The API decides, with the scheduler's own rule;
 * its reason only selects a text here and is never shown itself.
 */
export function placementAnswer(
  placement: Placement,
  { active, heard, headlessOnly }: { active: number | null; heard: Heard; headlessOnly: boolean },
): { answer: string; why: string } {
  const limit = placement.job_limit;
  if (placement.can_take_jobs) {
    const free = limit === null || active === null ? 0 : limit - active;
    // A count that leaves no browser free was read at another moment than the answer, so no number is given.
    const more = free < 1 ? "jobs" : `${free}${active === 0 ? "" : " more"} ${free === 1 ? "job" : "jobs"}`;
    return {
      answer: `It can take ${more}${headlessOnly ? ", headless only" : ""}.`,
      why: headlessOnly
        ? "It is connected and has a free browser. It offers no visible browser window at the moment."
        : "It is connected and has a free browser. A job is placed here if it needs only what this worker offers.",
    };
  }
  switch (placement.reason) {
    case "DISABLED":
      return { answer: "It cannot take jobs. It was disabled.", why: "It cannot connect until it is enabled again." };
    case "DRAINING":
      return {
        answer: "It takes no new jobs. It was told to drain.",
        why:
          active === 0
            ? "It takes no new job, also after a restart, until it is enabled again."
            : `It finishes the ${active === 1 ? "job" : "jobs"} it has and takes no new one, also after a restart, until it is enabled again.`,
      };
    case "ERROR":
      return { answer: "It cannot take jobs. It reported an error.", why: "Its own log says which." };
    case "NOT_CONNECTED": {
      const last = heard.valid
        ? `It was last heard from ${heard.text}. `
        : heard.text === "never"
          ? "It has not been heard from yet. "
          : "";
      return {
        answer: "It cannot take jobs. It is not connected.",
        why: `${last}Check that the worker is running and can reach the API; its own log says why it stopped.`,
      };
    }
    case "UNSUPPORTED_VERSION":
      return { answer: "It cannot take jobs. Its version is too old.", why: "Update the worker." };
    case "OFFERS_NOTHING":
      return {
        answer: "It cannot take jobs. It offers no browser, mode, session type or workflow now.",
        why: "On Windows: headed jobs are withdrawn while the desktop is locked or nobody is signed in.",
      };
    case "FULL":
      return {
        answer:
          limit === null || limit < 1
            ? "It is full right now. All its browsers are busy."
            : limit === 1
              ? "It is full right now. Its only browser is busy."
              : `It is full right now. All ${limit} browsers are busy.`,
        why: `It takes the next job as soon as ${limit === 1 ? "its job" : "one of these"} ends. Nothing needs to be done.`,
      };
    case "POOL_FULL":
      return {
        answer: "It takes no job right now. Its pool already runs as many jobs as it may.",
        why: "The next job can start when one of them ends.",
      };
    case "TENANT_LIMIT_REACHED":
      return {
        answer: "It takes no job right now. Your organization already runs as many jobs as it may.",
        why: "The next job can start when one of them ends.",
      };
    default:
      return { answer: "It cannot take jobs.", why: "The API gives a reason this dashboard does not know. Upgrade the dashboard." };
  }
}

/**
 * What stands in the window of a browser without a job. "Free" needs both: the worker answers, and the scheduler would
 * use it (`placement`, null from an older API). The words are those of the headline above, which has the whole reason.
 */
export function emptyBrowser(
  { open, answers, silent }: { open: boolean; answers: boolean; silent: boolean },
  placement: Placement | null,
): { free: boolean; word: string } {
  const not = (word: string) => ({ free: false, word });
  if (!answers) return not(silent ? "No signal" : "Off");
  if (placement === null || placement.can_take_jobs) return open ? { free: true, word: "Free" } : not("Takes no new job");
  switch (placement.reason) {
    case "DRAINING":
      return not("Takes no new job");
    case "NOT_CONNECTED":
      return not("Not connected");
    case "FULL":
    case "POOL_FULL":
    case "TENANT_LIMIT_REACHED":
      return not("Takes no job right now");
    default:
      return not("Cannot take jobs");
  }
}

const KINDS: Record<string, string> = {
  "linux/docker": "Linux, in a container",
  "linux/linux_headed": "Linux, with a virtual screen for visible browser windows",
  "windows/windows_native": "Windows, installed directly",
};

/** The platform and environment in words, or null when the pair is not a known one. */
export function kindText(platform: string | null, environment: string | null): string | null {
  const key = `${platform}/${environment}`;
  return Object.hasOwn(KINDS, key) ? KINDS[key] : null;
}

const isText = (value: unknown): value is string => typeof value === "string";
const isTextList = (value: unknown): value is string[] => Array.isArray(value) && value.every(isText);
const isCount = (value: unknown): value is number => typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
const isShare = (value: unknown): value is number => typeof value === "number" && value >= 0 && value <= 1;
const isObject = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

type WorkflowRef = { name: string; version: string };
const isWorkflowList = (value: unknown): value is WorkflowRef[] =>
  Array.isArray(value) &&
  value.every((entry: unknown) => {
    if (typeof entry !== "object" || entry === null) return false;
    const { name, version } = entry as Record<string, unknown>;
    return isText(name) && isText(version);
  });

/** `{name: {version: checksum}}`, as a worker reports the code of its workflows. */
const isChecksumMap = (value: unknown): boolean =>
  isObject(value) && Object.values(value).every((versions) => isObject(versions) && Object.values(versions).every(isText));

type Reported = Pick<WorkerDetail, "capabilities" | "resource_capacity" | "resource_usage">;

/** Every key the page puts into words, with the values it can read. `features`, `workflow_checksums` and `secret_names` are for the API: only in the raw JSON. */
const KNOWN: Record<keyof Reported, Record<string, (value: unknown) => boolean>> = {
  capabilities: {
    browsers: isTextList,
    execution_modes: isTextList,
    session_modes: isTextList,
    workflow_tags: isTextList,
    features: isTextList,
    workflows: isWorkflowList,
    workflow_checksums: isChecksumMap,
    secret_names: isTextList,
    max_concurrency: isCount,
  },
  resource_capacity: { cpu_cores: isCount, memory_mb: isCount },
  resource_usage: { cpu: isShare, memory: isShare },
};

/** What the page does not put into words: keys it does not know, and known ones whose value it cannot read. */
export function alsoReported(worker: Reported): Array<{ name: string; value: unknown }> {
  return (Object.keys(KNOWN) as Array<keyof Reported>).flatMap((part) =>
    Object.entries(worker[part])
      .filter(([key, value]) => !Object.hasOwn(KNOWN[part], key) || (value !== null && !KNOWN[part][key](value)))
      .map(([key, value]) => ({ name: part === "capabilities" ? key : `${part}.${key}`, value })),
  );
}

/** A reported list, or why there is none: not sent, or sent in a form the page cannot read. */
export type Listed<T> = T[] | "missing" | "unreadable";

function listed<T>(value: unknown, readable: (value: unknown) => value is T[]): Listed<T> {
  if (value === undefined || value === null) return "missing";
  return readable(value) ? value : "unreadable";
}

const BROWSERS: Record<string, string> = { chromium: "Chromium", firefox: "Firefox", webkit: "WebKit" };
const MODES: Record<string, string> = {
  headless: "Headless (no visible window)",
  headed: "Headed (a visible browser window)",
};
const SESSIONS: Record<string, string> = {
  ephemeral: "Temporary (nothing is kept after a job)",
  persistent: "Persistent (kept between jobs)",
};

function inWords(list: Listed<string>, words: Record<string, string>): Listed<string> {
  return typeof list === "string" ? list : list.map((entry) => (Object.hasOwn(words, entry) ? words[entry] : entry));
}

export type Offers = {
  browsers: Listed<string>;
  modes: Listed<string>;
  sessions: Listed<string>;
  tags: Listed<string>;
  workflows: Listed<{ name: string; versions: string[] }>;
};

export function offersOf(capabilities: Record<string, unknown>): Offers {
  const refs = listed(capabilities.workflows, isWorkflowList);
  const versions = new Map<string, string[]>();
  if (typeof refs !== "string") {
    for (const { name, version } of refs) versions.set(name, [...(versions.get(name) ?? []), version]);
  }
  return {
    browsers: inWords(listed(capabilities.browsers, isTextList), BROWSERS),
    modes: inWords(listed(capabilities.execution_modes, isTextList), MODES),
    sessions: inWords(listed(capabilities.session_modes, isTextList), SESSIONS),
    tags: listed(capabilities.workflow_tags, isTextList),
    workflows: typeof refs === "string" ? refs : [...versions].map(([name, found]) => ({ name, versions: found })),
  };
}

/** Why there is no list, or null when there is one with something in it. */
export function noList(list: Listed<unknown>): string | null {
  if (list === "missing") return "not reported";
  if (list === "unreadable") return "not readable, see “Also reported”";
  return list.length === 0 ? "none now" : null;
}

export function listText(list: Listed<string>): string {
  return noList(list) ?? (list as string[]).join(", ");
}

/** A Windows worker that offers no headed mode now. It may be set up for it: it sends only what it offers. */
export function withoutHeaded({ environment, capabilities }: Pick<WorkerDetail, "environment" | "capabilities">): boolean {
  const modes = capabilities.execution_modes;
  return environment === "windows_native" && isTextList(modes) && !modes.includes("headed");
}

/** A share of the machine in whole percent, or null when it was not reported or cannot be one. */
export function percentOf(usage: Record<string, unknown>, key: "cpu" | "memory"): number | null {
  const value = usage[key];
  return isShare(value) ? Math.round(value * 100) : null;
}

/** "8 CPU cores, 16 GB memory", with only the parts that were reported; null when there is none. */
export function sizeText(capacity: Record<string, unknown>): string | null {
  const { cpu_cores: cores, memory_mb: memory } = capacity;
  const parts: string[] = [];
  if (isCount(cores)) parts.push(cores === 1 ? "1 CPU core" : `${cores} CPU cores`);
  if (isCount(memory)) parts.push(`${memory < 1024 ? `${memory} MB` : `${Number((memory / 1024).toFixed(1))} GB`} memory`);
  return parts.length === 0 ? null : parts.join(", ");
}
