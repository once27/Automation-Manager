import "server-only";
import { cache } from "react";
import { apiGet, type ApiResult } from "./api";
import { currentTimeMs, isMissing, isUuid, pageSlice, shortDuration } from "./format";
import { parseArtifactPage, parseAttemptPage, parseEventPage, parseJobDetail, parseWorker, parseWorkflowDetail } from "./guards";
import { lastRunUnknown, ranWorkflowLast, runFinished, type RetryReason } from "./job-actions";
import { tellStory, type Story } from "./story";
import type { JobArtifact, JobAttempt, JobDetail, JobEvent, Page } from "./types";

// What the API knows about one job, for its report and for the short view beside the list. No file is fetched here.

// Up to 200 attempts, events and artifacts are shown, and the page says when more exist. The API returns them
// oldest first. Events are paged (`?events=<offset>`), so one row more than a page is asked for; artifacts are
// not paged by the API, so all arrive and only the first 200 are drawn.
export const LIST_LIMIT = 200;

/** The title and the page read the same record; `cache` makes that one request per view. */
export const getJob = cache((id: string) => apiGet(`/api/v1/jobs/${id}`, {}, parseJobDetail));

/** The names that are known, by worker id. The page never fails because of one: its short id stands in. */
async function workerNames(id: string | null | undefined): Promise<Record<string, string>> {
  // Anything but a UUID stays out of the request path.
  if (!id || !isUuid(id)) return {};
  const result = await apiGet(`/api/v1/workers/${id}`, {}, parseWorker);
  return result.ok && !isMissing(result.data.name) ? { [id]: String(result.data.name) } : {};
}

export type JobReport = {
  job: JobDetail;
  now: number;
  story: Story;
  attempts: { shown: JobAttempt[]; hasMore: boolean } | null;
  /** Every event, or null when only some are known. */
  allEvents: JobEvent[] | null;
  names: Record<string, string>;
  outcomeUnknown: boolean;
  retryReason: RetryReason | undefined;
  attemptsResult: ApiResult<Page<JobAttempt>>;
  eventsResult: ApiResult<Page<JobEvent>>;
  artifactsResult: ApiResult<Page<JobArtifact>>;
};

/** The `retry_safe` of the job's workflow version, or null when it cannot be read: then the API's answer asks. */
async function repeatable({ workflow_family_id: family, workflow_version: version }: JobDetail): Promise<boolean | null> {
  if (family === null || !isUuid(family)) return null;
  const result = await apiGet(`/api/v1/workflows/${family}`, {}, parseWorkflowDetail);
  return result.ok ? (result.data.versions.find((item) => item.version === version)?.retry_safe ?? null) : null;
}

/** `id` must be a UUID. */
export async function loadReport(id: string, offset = 0): Promise<ApiResult<JobReport>> {
  const [jobResult, attemptsResult, eventsResult, artifactsResult] = await Promise.all([
    getJob(id),
    apiGet(`/api/v1/jobs/${id}/attempts`, { limit: LIST_LIMIT + 1 }, parseAttemptPage),
    apiGet(`/api/v1/jobs/${id}/events`, { limit: LIST_LIMIT + 1, offset: offset || undefined }, parseEventPage),
    apiGet(`/api/v1/jobs/${id}/artifacts`, {}, parseArtifactPage),
  ]);
  if (!jobResult.ok) return jobResult;
  // parseJobDetail copied only the displayed fields: the detail response also carries the job's input, result,
  // execution and requirements, which no page sees. The result has a page of its own.
  const job = jobResult.data;
  const now = currentTimeMs();
  const attempts = attemptsResult.ok ? pageSlice(attemptsResult.data.items, LIST_LIMIT) : null;
  // From part of the events the story would be wrong: finished work would look as if it still ran.
  const allEvents =
    eventsResult.ok && offset === 0 && eventsResult.data.items.length <= LIST_LIMIT ? eventsResult.data.items : null;
  const every = attempts !== null && !attempts.hasMore;
  const story = tellStory({
    status: job.status,
    maxAttempts: job.max_attempts,
    attempts: attempts?.shown ?? null,
    allAttempts: every,
    events: allEvents,
    now,
    words: (seconds) => shortDuration(seconds, true),
  });
  const names = await workerNames(attempts?.shown.at(-1)?.worker_id);
  const outcomeUnknown = lastRunUnknown(every ? attempts.shown : null, allEvents);
  // One success among the runs that are shown is enough, also when newer ones are not.
  const retryReason = runFinished(attempts?.shown ?? null)
    ? "finished"
    : job.status === "FAILED" && ranWorkflowLast(every ? attempts.shown : null, allEvents) && (await repeatable(job)) === false
      ? "acted"
      : undefined;
  return {
    ok: true,
    data: {
      job,
      now,
      story,
      attempts,
      allEvents,
      names,
      outcomeUnknown,
      retryReason,
      attemptsResult,
      eventsResult,
      artifactsResult,
    },
  };
}
