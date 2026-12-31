// Cancelling a job and running it again, in words: what each does (the API's jobs/state_machine.py and
// jobs/service.py) and when it can be asked for. Only types are imported, so tests can load this file directly.
import type { Offer } from "./actions";
import type { JobAttempt, JobDetail, JobEvent, JobSummary } from "./types";

export type JobAction = "cancel" | "retry";
export type RetryReason = "finished" | "acted";

/** What the button sends: `version` is that of the job the question was about, `confirmed` that the box was ticked. */
export type JobChange = { action: JobAction; version: number; confirmed: boolean };

const isVersion = (value: unknown): value is number =>
  typeof value === "number" && Number.isSafeInteger(value) && value >= 1;

/** Exactly the three known fields, or undefined. */
export function parseJobChange(value: unknown): JobChange | undefined {
  if (typeof value !== "object" || value === null || Object.keys(value).sort().join() !== "action,confirmed,version") {
    return undefined;
  }
  const { action, version, confirmed } = value as Record<string, unknown>;
  if ((action !== "cancel" && action !== "retry") || !isVersion(version) || typeof confirmed !== "boolean") return undefined;
  // Only a retry has something to confirm.
  return confirmed && action !== "retry" ? undefined : { action, version, confirmed };
}

/**
 * Whether it is known that nobody knows what the last run did, by the API's rule: the latest run that was granted and
 * not handed back. `attempts` is null when the newest may be missing, `events` when some are. False proves nothing:
 * the API decides, and then the question is asked again with the box (`Offer.followUp`).
 */
export function lastRunUnknown(
  attempts: ReadonlyArray<JobAttempt> | null,
  events: ReadonlyArray<JobEvent> | null,
): boolean {
  return lastRun(attempts, events)?.outcome_unknown === true;
}

/**
 * Whether the last run's workflow ran and failed, so that what it did on a website stays done. The API then asks
 * before a retry, unless the workflow version is safe to repeat.
 */
export function ranWorkflowLast(attempts: ReadonlyArray<JobAttempt> | null, events: ReadonlyArray<JobEvent> | null): boolean {
  const code = lastRun(attempts, events)?.error_code;
  return code === "WORKFLOW_ERROR" || code === "RESULT_TOO_LARGE" || code === "RESULT_NOT_SERIALIZABLE";
}

function lastRun(attempts: ReadonlyArray<JobAttempt> | null, events: ReadonlyArray<JobEvent> | null): JobAttempt | undefined {
  return attempts?.findLast(
    ({ id, status }) =>
      status !== "REJECTED" &&
      status !== "EXPIRED" &&
      (events === null || events.some((event) => event.event_type === "job.started" && event.attempt_id === id)),
  );
}

/**
 * Whether a run of a job that did not succeed finished its work all the same: it was declared lost, and its worker
 * reported the success later. The API asks before a retry then too. `attempts` is null when they are not all known.
 */
export function runFinished(attempts: ReadonlyArray<JobAttempt> | null): boolean {
  return attempts?.some(({ status }) => status === "SUCCEEDED") === true;
}

const NO_WAY_BACK = "A cancelled job cannot be retried. To run it after all, submit it again.";
const WAITING = ["No run of it is going on, so it ends now.", NO_WAY_BACK];
const WITH_A_WORKER = [
  "The worker is told to stop; if the job finishes first, its result counts.",
  "What it has done on a website by then stays done. If the worker does not get the order, or cannot stop a job, the job may run on to its end.",
  NO_WAY_BACK,
];
const CANCEL_TOLD: Partial<Record<string, string[]>> = {
  QUEUED: WAITING,
  RETRY_PENDING: WAITING,
  DISPATCHED: WITH_A_WORKER,
  RUNNING: WITH_A_WORKER,
};

const AGAIN = "It goes back into the queue and starts from the beginning, with one more run allowed. What is recorded so far is kept.";
const CHECK_FIRST = "This run may already have done its work on the website. Check there first.";

export const DEADLINE_PASSED = "This job cannot be retried: its deadline has passed. Submit a new job instead.";

/** Whether the API would refuse every retry because of the deadline. Its own clock decides in the end. */
export function deadlinePassed({ status, deadline_at: deadline }: Pick<JobDetail, "status" | "deadline_at">, now: number): boolean {
  return (status === "FAILED" || status === "TIMED_OUT") && deadline !== null && Date.parse(deadline) <= now;
}

/** The one action that makes sense for this job now, with the question it asks first, or none. */
export function jobOffers(
  { id, status, version }: Pick<JobSummary, "id" | "status" | "version">,
  outcomeUnknown: boolean,
  /** Why else the work may be done: an earlier run finished it, or the workflow ran and is not safe to repeat. */
  why?: RetryReason,
): Offer[] {
  if (status === null || !isVersion(version)) return [];
  const common = { state: `${status} ${version}`, instead: null, path: `/actions/jobs/${id}` };

  if (Object.hasOwn(CANCEL_TOLD, status)) {
    return [
      {
        ...common,
        id: "cancel",
        label: "Cancel",
        question: "Cancel this job?",
        told: CANCEL_TOLD[status] ?? [],
        confirm: "Cancel the job",
        bad: true,
        body: { action: "cancel", version, confirmed: false },
      },
    ];
  }
  if (status !== "FAILED" && status !== "TIMED_OUT") return [];

  const retry: Offer = {
    ...common,
    id: "retry",
    label: "Retry",
    question: "Run this job again?",
    told: [AGAIN],
    confirm: "Retry the job",
    bad: false,
    body: { action: "retry", version, confirmed: false },
  };
  const unsure: Offer = {
    ...retry,
    question: "Run this job again, although it is not known what the last run did?",
    told: [CHECK_FIRST, AGAIN],
    tick: "I have checked the website, and the job may run again.",
    bad: true,
    body: { action: "retry", version, confirmed: true },
  };
  if (why === "finished") {
    return [
      {
        ...unsure,
        question: "Run this job again, although an earlier run already finished its work?",
        told: ["The worker reported later that an earlier run had finished its work, so a retry repeats it. Check on the website first.", AGAIN],
        tick: "I know that the work is already done, and the job may run again.",
      },
    ];
  }
  if (outcomeUnknown) return [unsure];
  if (why === "acted") {
    return [
      {
        ...unsure,
        question: "Run this job again, although its action may already have happened?",
        told: ["The workflow ran before it failed, so the action may already have happened. Check on the website first.", AGAIN],
      },
    ];
  }
  return [
    { ...retry, followUp: { ...unsure, told: ["Nothing was changed yet: the job's action may already have happened.", ...unsure.told] } },
  ];
}

/** In the past, because the answer stays on the page and the job goes on. `status` is what the API made of the job. */
export function jobDone(action: JobAction, status: string | null): string {
  if (action === "retry") return "Done: you put the job back into the queue.";
  if (status === "CANCELLED") return "Done: you cancelled the job.";
  return "Done: you asked for the job to be stopped. If it finished first, its result counts.";
}

/** The answer to a stale version. `status` is the job's state by now, or null when it could not be read. */
export function jobMovedOn(status: string | null): string {
  return `The job has moved on${status === null ? "" : ` (now ${status})`}. Nothing was changed.`;
}

/** Why the API refused with 409, in plain words, or undefined for a code this dashboard does not know. */
export function jobConflict(action: JobAction, code: string | undefined): string | undefined {
  switch (code) {
    case "WORKFLOW_DISABLED":
      return "The job's workflow is disabled, so it cannot run again. Nothing was changed.";
    case "DEADLINE_PASSED":
      return "The job's deadline has passed, so it cannot run again. Nothing was changed. Submit a new job instead.";
    case "OUTCOME_UNKNOWN":
      return "The job's work may already have been done, and nobody confirmed that it may run again. Nothing was changed.";
    case "RETRY_LIMIT_REACHED":
      return "The job cannot be given one more run: it has reached the highest number there is. Nothing was changed.";
    case "JOB_TERMINAL":
    case "INVALID_JOB_TRANSITION":
      return action === "cancel"
        ? "The job is in a state in which it cannot be cancelled. Nothing was changed."
        : "Only a job that failed or ran out of time can be retried. Nothing was changed.";
    default:
      return undefined;
  }
}
