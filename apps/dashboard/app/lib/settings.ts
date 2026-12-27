// What the Settings page says, in words. Only types are imported, so tests can load this file directly.
import type { TenantSettings } from "./types";

export type Setting = {
  /** Names the setting in the page's test ids. */
  id: "jobs" | "files" | "traces";
  title: string;
  value: string;
  /** Where the value comes from, or what it means. */
  why: string;
  /** What it covers. */
  about: string;
  /** The operator's command that changes it. */
  command: string;
};

export const API_WITHOUT_SETTINGS =
  "This BrowserFleet API is too old to say what is set for this tenant. Upgrade it to see the settings here.";

const days = (count: number) => (count === 1 ? "1 day" : `${count.toLocaleString("en-US")} days`);

function filesWhy({ days: kept, source }: TenantSettings["artifact_retention"]): string {
  if (source === "tenant") return "This period was set for this tenant.";
  if (source === "forever") return "“Keep forever” was set for this tenant.";
  return kept === null
    ? "No period was set for this tenant, and this installation has no default."
    : "This is the default of this installation. No other period was set for this tenant.";
}

export function readSettings({ max_concurrent_jobs: limit, artifact_retention: files, traces }: TenantSettings): Setting[] {
  return [
    {
      id: "jobs",
      title: "Jobs at the same time",
      value: limit === null ? "No limit" : limit === 1 ? "1 job" : `${limit.toLocaleString("en-US")} jobs`,
      why:
        limit === null
          ? "No limit was set for this tenant."
          : `No further job starts while ${limit === 1 ? "one job" : "this many jobs"} of the tenant ${limit === 1 ? "is" : "are"} on workers. Lowering the limit stops nothing that already runs.`,
      about: `More jobs can always be submitted: they wait for their turn.${
        limit === null ? " How many run at once depends on the workers and pools." : ""
      }`,
      command: "set-tenant-limit",
    },
    {
      id: "files",
      title: "How long files are kept",
      value: files.days === null ? "Forever" : days(files.days),
      why: filesWhy(files),
      about: "This is for the screenshots and logs that jobs record from now on. Older files may be kept for another period.",
      command: "set-artifact-retention",
    },
    {
      id: "traces",
      title: "Traces",
      value: traces.allowed ? `Allowed, kept for ${days(traces.max_days)}` : "Not allowed",
      why: traces.allowed
        ? "A job records a trace only if it asks for one."
        : `Jobs of this tenant cannot record traces. If they are allowed, a new one is kept for ${days(traces.max_days)}.`,
      about: "A trace holds everything the browser saw and typed, passwords included, so it is never kept forever.",
      command: "set-artifact-capture",
    },
  ];
}
