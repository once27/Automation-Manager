// Workflows and their versions in words. Only types are imported, so tests can load this file directly.
import type { ResultAccess, WorkflowSummary, WorkflowVersion } from "./types";

/** Who sees the results and screenshots of a version. A dash stands for an answer this dashboard does not know. */
const WHO_SEES: Record<ResultAccess, string | null> = {
  not_said: "Not said yet",
  job_readers: "Everybody who sees jobs",
  restricted: "Restricted",
  other: null,
};

export function whoSees(access: ResultAccess | null): string | null {
  return access === null ? null : WHO_SEES[access];
}

/** What happens to a job whose run failed or was lost (ADR-0010), or null when the API did not say. */
export function afterFailure(retrySafe: boolean | null): string | null {
  if (retrySafe === null) return null;
  return retrySafe ? "Safe to repeat: the job is tried again by itself while it has tries left." : "Not safe to repeat: the job ends, and a person decides.";
}

/** The version that describes a workflow in one line: the newest one that jobs can use, else the newest. The API lists the oldest first. */
export function leadingVersion(versions: readonly WorkflowVersion[]): WorkflowVersion | undefined {
  return versions.findLast(({ enabled }) => enabled === true) ?? versions.at(-1);
}

export function versionCount(versions: readonly WorkflowVersion[]): string {
  const enabled = versions.filter((version) => version.enabled === true).length;
  if (versions.length === 1) return "its only version";
  return `${versions.length} versions, ${enabled} enabled`;
}

/** Whether new jobs can use it, as a headline. */
export function workflowAnswer({ enabled }: Pick<WorkflowSummary, "enabled">, versions: readonly WorkflowVersion[]): string {
  if (enabled === false) return "No new job can use it";
  if (versions.length === 0) return "It has no version that a job could use";
  if (versions.every((version) => version.enabled === false)) return "No version is enabled, so no new job can use it";
  if (enabled === null || !versions.some((version) => version.enabled === true)) return "It is not known whether new jobs can use it";
  return "New jobs can use it";
}

/** One line under the list's title. */
export function workflowsSay(shown: readonly Pick<WorkflowSummary, "enabled">[], all: boolean): string {
  const what = "The only programs that workers may run.";
  if (!all || shown.length === 0) return what;
  const off = shown.filter(({ enabled }) => enabled === false).length;
  return `${what} There ${shown.length === 1 ? "is 1" : `are ${shown.length}`}${off > 0 ? `, and ${off} ${off === 1 ? "is" : "are"} disabled` : ""}.`;
}
