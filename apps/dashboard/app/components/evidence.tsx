import type { ReactNode } from "react";
import { FILE_PROBLEMS, fileKind, traceRefused, type FileKind } from "../lib/files";
import { formatBytes, formatDuration, isUuid } from "../lib/format";
import { hasEnded } from "../lib/job-list";
import { ranSeconds } from "../lib/story";
import type { JobArtifact, JobAttempt } from "../lib/types";
import { JobState } from "./job-state";
import { buttonVariants } from "./ui/button";
import { WorkerName, type WorkerNames } from "./worker-name";

// Every link here is a plain <a>, never <Link>: opening a file writes an audit entry, and a result is loaded only when
// somebody asks for it, so nothing may be fetched ahead.

/** A stored file with the attempt that left it, if that is known, in place of the attempt's id. */
export type FileOfJob = Omit<JobArtifact, "attempt_id"> & { attempt: Pick<JobAttempt, "attempt_number" | "status"> | null };

export function withAttempts(artifacts: JobArtifact[], attempts: JobAttempt[]): FileOfJob[] {
  return artifacts.map(({ attempt_id, ...file }) => {
    const found = attempts.find((item) => item.id === attempt_id);
    return { ...file, attempt: found ? { attempt_number: found.attempt_number, status: found.status } : null };
  });
}

const filePath = (jobId: string, artifact: FileOfJob) => `/jobs/${jobId}/files/${artifact.id}`;

/** Where a person opens this file, or null for a kind that is not passed on. */
export function openPath(jobId: string, artifact: FileOfJob): { href: string; text: string } | null {
  const kind = fileKind(artifact.artifact_type);
  if (kind === null || !isUuid(artifact.id)) return null;
  if (kind === "log") return { href: `/jobs/${jobId}/log/${artifact.id}`, text: "Read" };
  return { href: filePath(jobId, artifact), text: kind === "trace" ? "Download" : "Open" };
}

const newest = (files: FileOfJob[] | null, kind: FileKind) =>
  files?.findLast((item) => item.artifact_type === kind && isUuid(item.id));

/**
 * The newest screenshot of a job, or why there is none. That of a failed job is in view, any other one is fetched when
 * its part is opened. React keeps the <img> when the page refreshes itself, so it is fetched once: every fetch writes an
 * audit entry. A file that the API keeps from the reader is explained, and never asked for.
 */
export function JobPicture({
  jobId,
  files,
  status,
  failed,
  brief = false,
}: Readonly<{
  jobId: string;
  /** Null when they could not be loaded. */
  files: FileOfJob[] | null;
  status: string | null;
  failed: boolean;
  /** Says nothing where there simply is no picture. */
  brief?: boolean;
}>) {
  const screenshot = newest(files, "screenshot");
  if (screenshot && !screenshot.download_withheld) {
    const source = screenshot.attempt;
    const number = source?.attempt_number ?? null;
    const moment =
      source?.status === "FAILED" || source?.status === "TIMED_OUT" ? "at the moment of the failure" : "at the end of the run";
    const caption = `Screenshot ${moment}${number === null ? "" : `, attempt ${number}`}.`;
    const image = (
      <div className="shot-box">
        {/* next/image would fetch, store and resize the file on the server. "lazy" also keeps React from adding a
            preload for the picture, which could be a second, audited request. */}
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img key={screenshot.id} className="shot" src={filePath(jobId, screenshot)} alt={caption} loading="lazy" />
        <p className="shot-text">
          <span>{caption}</span>
          <a href={filePath(jobId, screenshot)}>Open full size</a>
        </p>
      </div>
    );
    if (failed) return image;
    const size = screenshot.size_bytes === null ? "" : ` (${formatBytes(screenshot.size_bytes)})`;
    return (
      <details className="shots">
        <summary>{`Screenshot at the end${size}`}</summary>
        {image}
      </details>
    );
  }

  let why = "No screenshot is stored.";
  let title: string | null = null;
  if (files === null) why = "The files could not be loaded.";
  else if (screenshot) {
    title = "There is a screenshot that you may not see";
    why = FILE_PROBLEMS.restricted;
  } else if (brief) return null;
  else if (!hasEnded(status)) {
    title = status === "RUNNING" || status === "CANCEL_REQUESTED" ? "No picture while it runs" : "No browser works on it now";
    why = "Files arrive when a run ends.";
  }
  return (
    <div className="job-plate">
      {title === null ? null : <b>{title}</b>}
      <p data-testid="no-picture">{why}</p>
    </div>
  );
}

function FileRow({ title, note, children }: Readonly<{ title: ReactNode; note: ReactNode; children?: ReactNode }>) {
  return (
    <div className="file">
      <div>
        <b>{title}</b>
        <span className="step-note">{note}</span>
      </div>
      {children}
    </div>
  );
}

/** The most attempts that are listed beside the steps; the table has all of them. */
const TRIES = 5;

/** The newest attempts, and the newest log and recording of a job. */
export function TriesAndFiles({
  jobId,
  files,
  attempts,
  names,
  restricted,
}: Readonly<{
  jobId: string;
  files: FileOfJob[] | null;
  attempts: JobAttempt[] | null;
  names: WorkerNames;
  /** Whether the results of the job's workflow version are restricted. */
  restricted: boolean;
}>) {
  const [log, trace] = [newest(files, "log"), newest(files, "trace")];
  /** Which attempt left the file, if there was more than one. */
  const of = (file: FileOfJob) => {
    const number = file.attempt?.attempt_number ?? null;
    return attempts !== null && attempts.length > 1 && number !== null ? `attempt ${number}` : null;
  };
  const join = (...parts: Array<string | null>) => parts.filter((part) => part !== null).join(" · ");
  const tries = (attempts ?? []).slice(-TRIES);
  return (
    <section className="job-half">
      <div className="head">
        <h2>Tries and files</h2>
        {attempts !== null && attempts.length > TRIES ? <span className="muted">{`the last ${TRIES} of ${attempts.length} tries`}</span> : null}
      </div>
      {attempts === null ? <p className="muted">The attempts could not be loaded.</p> : null}
      {attempts?.length === 0 ? <p className="muted">Not sent to a worker yet.</p> : null}
      {tries.map((attempt) => {
        const seconds = ranSeconds(attempt);
        return (
          <FileRow
            key={attempt.id}
            title={attempt.attempt_number === null ? "Attempt" : `Attempt ${attempt.attempt_number}`}
            note={
              <>
                on <WorkerName id={attempt.worker_id} names={names} />
                {seconds === null ? null : `, ran ${formatDuration(seconds)}`}
              </>
            }
          >
            <JobState status={attempt.status} />
          </FileRow>
        );
      })}
      {files === null ? <p className="muted">The files could not be loaded.</p> : null}
      {log ? (
        <FileRow title="Log of the run" note={log.download_withheld ? "Your access does not include it." : join("readable here", of(log))}>
          {log.download_withheld ? null : (
            <a className={buttonVariants()} href={`/jobs/${jobId}/log/${log.id}`}>
              Read the log
            </a>
          )}
        </FileRow>
      ) : null}
      {trace ? (
        <FileRow
          title="Recording (Playwright trace)"
          note={
            trace.download_withheld ? (
              <span data-testid="trace-refused">{traceRefused(restricted)}</span>
            ) : (
              <>
                {join(trace.size_bytes === null ? null : formatBytes(trace.size_bytes), of(trace))}. Can hold passwords and
                cookies, so it needs a permission of its own. Opens on your own PC: <code>playwright show-trace</code>
              </>
            )
          }
        >
          {trace.download_withheld ? null : (
            <a className={buttonVariants()} href={filePath(jobId, trace)}>
              Download
            </a>
          )}
        </FileRow>
      ) : null}
    </section>
  );
}
