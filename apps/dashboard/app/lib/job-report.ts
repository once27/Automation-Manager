import "server-only";
import { cache } from "react";
import { apiGet, type ApiResult } from "./api";
import { currentTimeMs, isMissing, isUuid, pageSlice, shortDuration } from "./format";
import { parseArtifactPage, parseAttemptPage, parseEventPage, parseJobDetail, parseWorker } from "./guards";
import { lastRunUnknown } from "./job-actions";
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
  attemptsResult: ApiResult<Page<JobAttempt>>;
  eventsResult: ApiResult<Page<JobEvent>>;
  artifactsResult: ApiResult<Page<JobArtifact>>;
};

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
  return {
    ok: true,
    data: { job, now, story, attempts, allEvents, names, outcomeUnknown, attemptsResult, eventsResult, artifactsResult },
  };
}
