// Only the fields the dashboard renders, after coercion by guards.ts. Job `input`, `execution` and
// `requirements` are not declared and never copied, so they cannot be rendered by accident. A job's result is only
// in `JobResult`, which its own page alone asks for.
// This file must stay free of imports so tests can load it directly.

export const JOB_STATES = [
  "QUEUED",
  "DISPATCHED",
  "RUNNING",
  "CANCEL_REQUESTED",
  "RETRY_PENDING",
  "SUCCEEDED",
  "FAILED",
  "CANCELLED",
  "TIMED_OUT",
] as const;
export type JobState = (typeof JOB_STATES)[number];

export const WORKER_STATUSES = [
  "REGISTERING",
  "ONLINE",
  "BUSY",
  "DRAINING",
  "OFFLINE",
  "DISABLED",
  "ERROR",
] as const;

/** Every displayed field is a string, a number or null (shown as a placeholder), never an object. */
export type JobSummary = {
  id: string;
  /** The stable id of the workflow across versions; what the jobs list filters by. */
  workflow_family_id: string | null;
  workflow_name: string | null;
  workflow_version: string | null;
  status: string | null;
  attempt_count: number | null;
  max_attempts: number | null;
  created_at: string | null;
  updated_at: string | null;
  version: number | null;
  /** Why the scheduler has not placed a queued job yet (API_ENDPOINTS.md, "Scheduling"). */
  scheduling_reason: string | null;
  // API_ENDPOINTS.md, "The last run". An API older than these leaves them out: null.
  /** How long the last run of an ended job took, without waiting. */
  last_run_duration_ms: number | null;
  /** When the current run was granted. Only while the job is RUNNING. */
  run_started_at: string | null;
  /** The error code of the latest attempt of a job that failed or timed out. */
  last_error_code: string | null;
};

/**
 * Who may see the results of a workflow version: `not_said` when nobody has said it, `other` for an answer this
 * dashboard does not know. The API decides at every request; here it only chooses words, and what is not shown.
 */
export type ResultAccess = "not_said" | "job_readers" | "restricted" | "other";

/** One job. `result_access` is null when the API is too old to say. */
export type JobDetail = JobSummary & {
  result_access: ResultAccess | null;
  /** There is a result, and this reader may not see it. */
  result_withheld: boolean;
  deadline_at: string | null;
};

export type JobResult = {
  status: string | null;
  result_access: ResultAccess | null;
  withheld: boolean;
  /** Whether the API gave a result, also one that is not shown. */
  exists: boolean;
  /** What the workflow returned: untrusted, and only ever shown as text. Null unless it may be shown. */
  values: Record<string, unknown> | null;
};

/** How many jobs ended in one window of time, by how they ended. */
export type EndedJobs = { succeeded: number; failed: number; timed_out: number; cancelled: number };

/** Exact counts of all jobs. Unlike other fields, a count is never null: see `parseJobStats`. */
export type JobStats = {
  /** The time on the database's clock when the jobs were counted, in milliseconds. */
  as_of: number;
  total: number;
  by_status: Record<JobState, number>;
  /** Jobs in a state this dashboard does not know. */
  other: number;
  queued_by_reason: Array<{ reason: string | null; count: number }>;
  last_hour: EndedJobs;
  last_day: EndedJobs;
};

export type JobAttempt = {
  id: string;
  attempt_number: number | null;
  worker_id: string | null;
  status: string | null;
  started_at: string | null;
  finished_at: string | null;
  error_code: string | null;
  error_message: string | null;
  outcome_unknown: boolean;
};

export type JobEvent = {
  id: string;
  event_type: string | null;
  source: string | null;
  /** The attempt the event belongs to, when it belongs to one. */
  attempt_id: string | null;
  payload: Record<string, unknown>;
  created_at: string | null;
};

/** What is known about a stored file. */
export type JobArtifact = {
  id: string;
  /** The attempt that left it. Used to find the attempt's number, never shown. */
  attempt_id: string | null;
  artifact_type: string | null;
  size_bytes: number | null;
  checksum: string | null;
  created_at: string | null;
  /** This reader would be refused the file. */
  download_withheld: boolean;
};

export type Worker = {
  id: string;
  name: string | null;
  platform: string | null;
  environment: string | null;
  pool_id: string | null;
  region: string | null;
  status: string | null;
  capabilities: Record<string, unknown>;
  resource_capacity: Record<string, unknown>;
  resource_usage: Record<string, unknown>;
  max_concurrency: number | null;
  active_jobs: number | null;
  worker_version: string | null;
  protocol_version: string | null;
  last_heartbeat_at: string | null;
  lease_expires_at: string | null;
};

export type WorkflowSummary = {
  /** The family id: what the jobs list filters by. */
  id: string;
  name: string | null;
  /** Null when the API did not say; never read as "disabled". */
  enabled: boolean | null;
  created_at: string | null;
};

/** The package reference, entrypoint, checksum and config schema are not declared, so they cannot be shown. */
export type WorkflowVersion = {
  id: string;
  version: string | null;
  enabled: boolean | null;
  retry_safe: boolean | null;
  /** Null when the API is too old to say. */
  result_access: ResultAccess | null;
  created_at: string | null;
};

export type WorkflowDetail = WorkflowSummary & { versions: WorkflowVersion[] };

export type WorkerPool = {
  id: string;
  name: string | null;
  description: string | null;
  labels: Record<string, unknown>;
  max_concurrency: number | null;
  created_at: string | null;
};

/** One API key, as the list shows it. The API never gives the key itself again. */
export type ApiKeyRow = {
  id: string;
  name: string | null;
  /** The first characters of the key, by which people recognise it. */
  key_prefix: string | null;
  /** What it may do. Null when the API did not say it properly; never read as "nothing". */
  scopes: string[] | null;
  status: string | null;
  created_at: string | null;
  last_used_at: string | null;
  /** Null: it has no end. `ends_unknown` tells that from an end that cannot be read. */
  expires_at: string | null;
  ends_unknown: boolean;
};

/** One persistent browser session. The API never says what is saved in it. A null list could not be read. */
export type BrowserSessionRow = {
  id: string;
  name: string | null;
  /** available, in_use, needs_reset, revoked or expired. */
  status: string | null;
  workflows: string[] | null;
  origins: string[] | null;
  /** Null: any pool. */
  worker_pool: string | null;
  /** Empty: any region. */
  regions: string[] | null;
  idle_timeout_seconds: number | null;
  created_at: string | null;
  expires_at: string | null;
  idle_expires_at: string | null;
  last_used_at: string | null;
  revoked_at: string | null;
  restore_failed_at: string | null;
  /** Null: nothing is saved. */
  state_version: number | null;
  current_job_id: string | null;
};

/** One run that had a browser session. */
export type SessionRun = {
  job_id: string;
  worker_id: string | null;
  status: string | null;
  created_at: string | null;
  released_at: string | null;
  outcome: string | null;
  not_saved_reason: string | null;
  base_version: number | null;
  saved_version: number | null;
};

export type Page<T> = { items: T[] };

/** Who is logged in, as the header shows it. */
export type Person = {
  /** The email address, or the provider's ID of the person if there is none. */
  name: string;
  tenant: string;
  role: string;
  /** What the API lets this person do. It decides again at every request; here it only chooses what is offered. */
  scopes: string[];
  others: Array<{ slug: string; name: string }>;
};

/** Whether a worker can be given a job now, as the scheduler sees it. */
export type Placement = {
  can_take_jobs: boolean;
  /** Why not. Only selects a text (`worker-words.ts`); it is never shown itself. */
  reason: string | null;
  job_limit: number | null;
};

/** One worker. `placement` is null when the API is too old to say. */
export type WorkerDetail = Worker & { placement: Placement | null };

/** A stretch of the usage history. CPU and memory are shares of the whole machine, 0 to 1; null is "no reading". */
export type UsageBucket = {
  from: string;
  cpu_avg: number | null;
  cpu_max: number | null;
  memory_avg: number | null;
  memory_max: number | null;
  active_jobs_max: number | null;
};

/** The last 24 hours of one worker. Stretches without a report are left out of `items`. */
export type UsageHistory = { as_of: string; window_seconds: number; bucket_seconds: number; items: UsageBucket[] };

/** What the operator has set for the tenant. Unlike other fields, none is ever unknown: see `parseTenantSettings`. */
export type TenantSettings = {
  /** The most jobs on workers at once; null is "no limit". */
  max_concurrent_jobs: number | null;
  /** How long a new file is kept, and where that comes from; null is "for ever". */
  artifact_retention: { days: number | null; source: "tenant" | "default" | "forever" };
  /** Whether jobs may record traces, and how many days a new one is kept. */
  traces: { allowed: boolean; max_days: number };
};

/** One run of a job on a worker, as the timeline draws it. `error_code` can be a worker's own text: it only selects words. */
export type TimelineRun = {
  job_id: string;
  attempt_number: number | null;
  worker_id: string | null;
  workflow_name: string | null;
  /** The job as it is now, which a later run may have decided. */
  job_status: string | null;
  status: string | null;
  error_code: string | null;
  // The worker's clock. The hand-over is the database's.
  started_at: string | null;
  finished_at: string | null;
  delivered_at: string | null;
};

/** The runs that go on, or ended lately. `truncated`: there were more, and those that started first are missing. */
export type Timeline = { as_of: number; truncated: boolean; items: TimelineRun[] };
