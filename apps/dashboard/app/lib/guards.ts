// Parse functions for API responses. Each builds a NEW object from the displayed fields only, so a field the
// dashboard does not show (a job's input, for instance) is never carried into the page. A job's result is copied by
// `parseJobResult` alone.
//
// Rule: a response is rejected (the caller shows "invalid response") when it cannot be keyed or iterated:
// not an object, no string `id`, `items` not an array, or an item that is not an object. Every other field is
// coerced: a string stays, a finite number or a boolean becomes text where text is expected, and null,
// undefined, an object or an array becomes null, which the pages show as a placeholder.
// No runtime imports, so tests can load this file directly.

import type {
  ApiKeyRow,
  BrowserSessionRow,
  EndedJobs,
  JobArtifact,
  JobAttempt,
  JobDetail,
  JobEvent,
  JobResult,
  JobState,
  JobStats,
  JobSummary,
  Page,
  Person,
  ResultAccess,
  SessionRun,
  Worker,
  WorkerPool,
  WorkflowDetail,
  WorkflowSummary,
  WorkflowVersion,
} from "./types";
import type { Placement, UsageBucket, UsageHistory, WorkerDetail } from "./types";
import type { TenantSettings } from "./types";
import type { Timeline, TimelineRun } from "./types";

type Raw = Record<string, unknown>;

function isRecord(value: unknown): value is Raw {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function text(value: unknown): string | null {
  if (typeof value === "string") return value;
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  if (typeof value === "boolean") return String(value);
  return null;
}

function num(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/** Only a real boolean counts: anything else is unknown, not false. */
function flag(value: unknown): boolean | null {
  return typeof value === "boolean" ? value : null;
}

function record(value: unknown): Raw {
  return isRecord(value) ? value : {};
}

function entity<T>(build: (raw: Raw, id: string) => T): (value: unknown) => T | undefined {
  return (value) => {
    if (!isRecord(value) || typeof value.id !== "string") return undefined;
    return build(value, value.id);
  };
}

function page<T>(parseItem: (value: unknown) => T | undefined): (value: unknown) => Page<T> | undefined {
  return (value) => {
    if (!isRecord(value) || !Array.isArray(value.items)) return undefined;
    const items: T[] = [];
    for (const raw of value.items) {
      const item = parseItem(raw);
      if (item === undefined) return undefined;
      items.push(item);
    }
    return { items };
  };
}

export const parseJob = entity<JobSummary>((raw, id) => ({
  id,
  workflow_family_id: text(raw.workflow_family_id),
  workflow_name: text(raw.workflow_name),
  workflow_version: text(raw.workflow_version),
  status: text(raw.status),
  attempt_count: num(raw.attempt_count),
  max_attempts: num(raw.max_attempts),
  created_at: text(raw.created_at),
  updated_at: text(raw.updated_at),
  version: num(raw.version),
  scheduling_reason: text(raw.scheduling_reason),
  last_run_duration_ms: num(raw.last_run_duration_ms),
  run_started_at: text(raw.run_started_at),
  last_error_code: text(raw.last_error_code),
}));

function resultAccess(value: unknown): ResultAccess | null {
  if (value === undefined) return null;
  if (value === null) return "not_said";
  return value === "job_readers" || value === "restricted" ? value : "other";
}

export function parseJobDetail(value: unknown): JobDetail | undefined {
  const job = parseJob(value);
  if (!job || !isRecord(value)) return undefined;
  return {
    ...job,
    result_access: resultAccess(value.result_access),
    result_withheld: value.result_withheld === true,
    deadline_at: text(value.deadline_at),
  };
}

/**
 * A job's result. One that nobody has said who may see is dropped here, so that neither the page nor its payload can
 * hold it. An answer that does not say whether a result is withheld is invalid.
 */
export function parseJobResult(value: unknown): JobResult | undefined {
  if (!isRecord(value)) return undefined;
  const { result, result_withheld: withheld } = value;
  if (typeof withheld !== "boolean" || (result !== null && !isRecord(result))) return undefined;
  const access = resultAccess(value.result_access);
  const mayShow = !withheld && access !== null && access !== "not_said";
  return { status: text(value.status), result_access: access, withheld, exists: result !== null, values: mayShow ? result : null };
}

export const parseAttempt = entity<JobAttempt>((raw, id) => ({
  id,
  attempt_number: num(raw.attempt_number),
  worker_id: text(raw.worker_id),
  status: text(raw.status),
  started_at: text(raw.started_at),
  finished_at: text(raw.finished_at),
  error_code: text(raw.error_code),
  error_message: text(raw.error_message),
  outcome_unknown: raw.outcome_unknown === true,
}));

export const parseEvent = entity<JobEvent>((raw, id) => ({
  id,
  event_type: text(raw.event_type),
  source: text(raw.source),
  attempt_id: text(raw.attempt_id),
  payload: record(raw.payload),
  created_at: text(raw.created_at),
}));

export const parseArtifact = entity<JobArtifact>((raw, id) => ({
  id,
  attempt_id: text(raw.attempt_id),
  artifact_type: text(raw.artifact_type),
  size_bytes: num(raw.size_bytes),
  checksum: text(raw.checksum),
  created_at: text(raw.created_at),
  download_withheld: raw.download_withheld === true,
}));

/** The signed link to a file: an http or https address, or the whole response is invalid. It never leaves the server. */
export function parseDownloadUrl(value: unknown): string | undefined {
  const { url } = record(value);
  return typeof url === "string" && /^https?:\/\//i.test(url) && URL.canParse(url) ? url : undefined;
}

export const parseWorker = entity<Worker>((raw, id) => ({
  id,
  name: text(raw.name),
  platform: text(raw.platform),
  environment: text(raw.environment),
  pool_id: text(raw.pool_id),
  region: text(raw.region),
  status: text(raw.status),
  capabilities: record(raw.capabilities),
  resource_capacity: record(raw.resource_capacity),
  resource_usage: record(raw.resource_usage),
  max_concurrency: num(raw.max_concurrency),
  active_jobs: num(raw.active_jobs),
  worker_version: text(raw.worker_version),
  protocol_version: text(raw.protocol_version),
  last_heartbeat_at: text(raw.last_heartbeat_at),
  lease_expires_at: text(raw.lease_expires_at),
}));

function workflowFields(raw: Raw, id: string): WorkflowSummary {
  return { id, name: text(raw.name), enabled: flag(raw.enabled), created_at: text(raw.created_at) };
}

export const parseWorkflow = entity<WorkflowSummary>(workflowFields);

export const parseWorkflowVersion = entity<WorkflowVersion>((raw, id) => ({
  id,
  version: text(raw.version),
  enabled: flag(raw.enabled),
  retry_safe: flag(raw.retry_safe),
  result_access: resultAccess(raw.result_access),
  created_at: text(raw.created_at),
}));

const parseVersions = page(parseWorkflowVersion);

/** A family with its versions. Versions that cannot be listed make the whole response invalid. */
export function parseWorkflowDetail(value: unknown): WorkflowDetail | undefined {
  if (!isRecord(value) || typeof value.id !== "string") return undefined;
  const versions = parseVersions({ items: value.versions });
  return versions && { ...workflowFields(value, value.id), versions: versions.items };
}

export const parsePool = entity<WorkerPool>((raw, id) => ({
  id,
  name: text(raw.name),
  description: text(raw.description),
  labels: record(raw.labels),
  max_concurrency: num(raw.max_concurrency),
  created_at: text(raw.created_at),
}));

export const parseJobPage = page(parseJob);
export const parseAttemptPage = page(parseAttempt);
export const parseEventPage = page(parseEvent);
export const parseArtifactPage = page(parseArtifact);
export const parseWorkerPage = page(parseWorker);
export const parseWorkflowPage = page(parseWorkflow);
export const parsePoolPage = page(parsePool);

export const parseKey = entity<ApiKeyRow>((raw, id) => ({
  id,
  name: text(raw.name),
  key_prefix: text(raw.key_prefix),
  scopes: Array.isArray(raw.scopes) && raw.scopes.every((scope) => typeof scope === "string") ? raw.scopes : null,
  status: text(raw.status),
  created_at: text(raw.created_at),
  last_used_at: text(raw.last_used_at),
  expires_at: isTimestamp(raw.expires_at) ? raw.expires_at : null,
  ends_unknown: raw.expires_at !== null && !isTimestamp(raw.expires_at),
}));
export const parseKeyPage = page(parseKey);

function texts(value: unknown): string[] | null {
  return Array.isArray(value) && value.every((item) => typeof item === "string") ? value : null;
}

export const parseBrowserSession = entity<BrowserSessionRow>((raw, id) => ({
  id,
  name: text(raw.name),
  status: text(raw.status),
  workflows: texts(raw.workflows),
  origins: texts(raw.origins),
  worker_pool: text(raw.worker_pool),
  regions: texts(raw.regions),
  idle_timeout_seconds: num(raw.idle_timeout_seconds),
  created_at: text(raw.created_at),
  expires_at: text(raw.expires_at),
  idle_expires_at: text(raw.idle_expires_at),
  last_used_at: text(raw.last_used_at),
  revoked_at: text(raw.revoked_at),
  restore_failed_at: text(raw.restore_failed_at),
  state_version: num(raw.state_version),
  current_job_id: text(raw.current_job_id),
}));
export const parseBrowserSessionPage = page(parseBrowserSession);

/** A run of a session has no id of its own: its job names it. */
function parseSessionRun(value: unknown): SessionRun | undefined {
  if (!isRecord(value) || typeof value.job_id !== "string") return undefined;
  return {
    job_id: value.job_id,
    worker_id: text(value.worker_id),
    status: text(value.status),
    created_at: text(value.created_at),
    released_at: text(value.released_at),
    outcome: text(value.outcome),
    not_saved_reason: text(value.not_saved_reason),
    base_version: num(value.base_version),
    saved_version: num(value.saved_version),
  };
}
export const parseSessionRunPage = page(parseSessionRun);

/** Every state, checked against `JobState` by the compiler (this file cannot import the list at runtime). */
const STATES: Record<JobState, true> = {
  QUEUED: true,
  DISPATCHED: true,
  RUNNING: true,
  CANCEL_REQUESTED: true,
  RETRY_PENDING: true,
  SUCCEEDED: true,
  FAILED: true,
  CANCELLED: true,
  TIMED_OUT: true,
};

/** The named fields of `value` when every one is a whole number from 0 up, else undefined. */
function counts<K extends string>(value: unknown, names: ReadonlyArray<K>): Record<K, number> | undefined {
  if (!isRecord(value)) return undefined;
  const found = {} as Record<K, number>;
  for (const name of names) {
    const count = value[name];
    if (typeof count !== "number" || !Number.isSafeInteger(count) || count < 0) return undefined;
    found[name] = count;
  }
  return found;
}

function endedWithin(value: unknown, seconds: number): EndedJobs | undefined {
  if (!Array.isArray(value)) return undefined;
  const entry: unknown = value.find((item) => isRecord(item) && item.window_seconds === seconds);
  return counts(entry, ["succeeded", "failed", "timed_out", "cancelled"]);
}

/**
 * The job counts. Stricter than the rule above: a count that is missing or not a whole number from 0 up makes the
 * whole response invalid, because a coerced count would be a wrong number on the page.
 * `other` is worked out as the total minus the known states, so a state only a later API knows is in it too.
 */
export function parseJobStats(value: unknown): JobStats | undefined {
  const top = counts(value, ["total", "other"]);
  if (!isRecord(value) || top === undefined || !Array.isArray(value.queued_by_reason)) return undefined;
  const byStatus = counts(value.by_status, Object.keys(STATES) as JobState[]);
  const lastHour = endedWithin(value.ended, 3600);
  const lastDay = endedWithin(value.ended, 86400);
  if (byStatus === undefined || lastHour === undefined || lastDay === undefined) return undefined;
  const asOf = typeof value.as_of === "string" ? Date.parse(value.as_of) : Number.NaN;
  if (Number.isNaN(asOf)) return undefined;

  const reasons: JobStats["queued_by_reason"] = [];
  for (const entry of value.queued_by_reason) {
    const counted = counts(entry, ["count"]);
    if (counted === undefined || !isRecord(entry)) return undefined;
    const { reason } = entry;
    if (reason !== null && typeof reason !== "string") return undefined;
    reasons.push({ reason, count: counted.count });
  }

  const other = top.total - Object.values(byStatus).reduce((sum, count) => sum + count, 0);
  if (other < 0) return undefined;
  return {
    as_of: asOf,
    total: top.total,
    by_status: byStatus,
    other,
    queued_by_reason: reasons,
    last_hour: lastHour,
    last_day: lastDay,
  };
}

/** Who is logged in. A tenant without a slug or a name cannot be chosen, so it is left out. */
export function parsePerson(value: unknown): Person | undefined {
  if (!isRecord(value)) return undefined;
  const user = record(value.user);
  const name = text(user.email) || text(user.subject);
  const tenant = text(record(value.tenant).name);
  const role = text(value.role);
  if (!name || !tenant || !role || !Array.isArray(value.other_tenants)) return undefined;
  const others: Person["others"] = [];
  for (const other of value.other_tenants) {
    const { slug, name: title } = record(other);
    if (typeof slug === "string" && slug && typeof title === "string" && title) others.push({ slug, name: title });
  }
  const scopes = Array.isArray(value.scopes) ? value.scopes.filter((scope) => typeof scope === "string") : [];
  return { name, tenant, role, scopes, others };
}

/** Null when the answer itself is missing: an API too old to give one, or one this dashboard cannot read. */
function placementOf(value: unknown): Placement | null {
  if (!isRecord(value) || typeof value.can_take_jobs !== "boolean") return null;
  return { can_take_jobs: value.can_take_jobs, reason: text(value.reason), job_limit: whole(value.job_limit) };
}

export function parseWorkerDetail(value: unknown): WorkerDetail | undefined {
  const worker = parseWorker(value);
  return worker && isRecord(value) ? { ...worker, placement: placementOf(value.placement) } : undefined;
}

function whole(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : null;
}

function share(value: unknown): number | null {
  return typeof value === "number" && value >= 0 && value <= 1 ? value : null;
}

function isTimestamp(value: unknown): value is string {
  return typeof value === "string" && /^\d{4}-\d{2}-\d{2}T/.test(value) && !Number.isNaN(Date.parse(value));
}

/**
 * The usage history. A time that cannot be placed on the chart makes the response invalid, and so does another
 * window than the 24 hours the page names. A reading that cannot be one becomes "no reading".
 */
export function parseUsageHistory(value: unknown): UsageHistory | undefined {
  if (!isRecord(value) || !Array.isArray(value.items) || !isTimestamp(value.as_of)) return undefined;
  const bucketSeconds = whole(value.bucket_seconds);
  if (value.window_seconds !== 86400 || bucketSeconds === null || bucketSeconds < 60) return undefined;
  if (value.items.length > Math.ceil(86400 / bucketSeconds) + 1) return undefined;
  const items: UsageBucket[] = [];
  for (const raw of value.items) {
    if (!isRecord(raw) || !isTimestamp(raw.from)) return undefined;
    items.push({
      from: raw.from,
      cpu_avg: share(raw.cpu_avg),
      cpu_max: share(raw.cpu_max),
      memory_avg: share(raw.memory_avg),
      memory_max: share(raw.memory_max),
      active_jobs_max: whole(raw.active_jobs_max),
    });
  }
  return { as_of: value.as_of, window_seconds: 86400, bucket_seconds: bucketSeconds, items };
}

function fromOne(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 1;
}

/**
 * The tenant's settings. Stricter than the rule at the top, as null has a meaning here: a value that is missing or odd
 * must not read as "no limit" or "for ever", so it makes the whole response invalid.
 */
export function parseTenantSettings(value: unknown): TenantSettings | undefined {
  if (!isRecord(value)) return undefined;
  const { max_concurrent_jobs: limit } = value;
  const { days, source } = record(value.artifact_retention);
  const { allowed, max_days: traceDays } = record(value.traces);
  if (limit !== null && !fromOne(limit)) return undefined;
  if (days !== null && !fromOne(days)) return undefined;
  if (source !== "tenant" && source !== "default" && source !== "forever") return undefined;
  if ((source === "tenant" && days === null) || (source === "forever" && days !== null)) return undefined;
  if (typeof allowed !== "boolean" || !fromOne(traceDays)) return undefined;
  return { max_concurrent_jobs: limit, artifact_retention: { days, source }, traces: { allowed, max_days: traceDays } };
}

/** A run has no id of its own: its job and its number name it. A time that cannot be read is no time. */
function parseTimelineRun(value: unknown): TimelineRun | undefined {
  if (!isRecord(value) || typeof value.job_id !== "string") return undefined;
  const at = (time: unknown) => (isTimestamp(time) ? time : null);
  return {
    job_id: value.job_id,
    attempt_number: num(value.attempt_number),
    worker_id: text(value.worker_id),
    workflow_name: text(value.workflow_name),
    job_status: text(value.job_status),
    status: text(value.status),
    error_code: text(value.error_code),
    started_at: at(value.started_at),
    finished_at: at(value.finished_at),
    delivered_at: at(value.delivered_at),
  };
}
const parseTimelineRuns = page(parseTimelineRun);

/** The timeline. Without its own time nothing can be placed, and whether runs are missing has to be said. */
export function parseTimeline(value: unknown): Timeline | undefined {
  const runs = parseTimelineRuns(value);
  if (!runs || !isRecord(value) || !isTimestamp(value.as_of) || typeof value.truncated !== "boolean") return undefined;
  return { as_of: Date.parse(value.as_of), truncated: value.truncated, items: runs.items };
}
