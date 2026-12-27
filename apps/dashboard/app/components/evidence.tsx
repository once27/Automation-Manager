import type { ReactNode } from "react";
import { FILE_PROBLEMS, fileKind, traceRefused, type FileKind } from "../lib/files";
import { formatBytes, isUuid } from "../lib/format";
import type { JobArtifact, JobAttempt } from "../lib/types";
import { cn } from "../lib/utils";
import { buttonVariants } from "./ui/button";
import { Card } from "./ui/card";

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

function FileRow({
  title,
  note,
  className,
  children,
}: Readonly<{ title: string; note: ReactNode; className?: string; children: ReactNode }>) {
  return (
    <div className={cn("file", className)}>
      <div>
        <b>{title}</b>
        <span className="sub">{note}</span>
      </div>
      {children}
    </div>
  );
}

/**
 * The way to the result, and the newest screenshot, log and recording of a job. The screenshot of a failed job is in
 * view, any other one is fetched when its part is opened. React keeps the <img> when the page refreshes itself, so it
 * is fetched once. A file that the API keeps from the reader is explained, and never asked for.
 */
export function Evidence({
  jobId,
  files: stored,
  result,
  restricted,
  severalAttempts,
  failed,
  over,
}: Readonly<{
  jobId: string;
  /** Null when they could not be loaded. */
  files: FileOfJob[] | null;
  /** Null when there is nothing to say about a result. */
  result: { note: string; open: boolean } | null;
  /** Whether the results of the job's workflow version are restricted. */
  restricted: boolean;
  severalAttempts: boolean;
  failed: boolean;
  over: boolean;
}>) {
  const newest = (kind: FileKind) => stored?.findLast((item) => item.artifact_type === kind && isUuid(item.id));
  const [screenshot, log, trace] = [newest("screenshot"), newest("log"), newest("trace")];
  /** Which attempt left the file, if there was more than one. */
  const of = (file: FileOfJob) => {
    const number = file.attempt?.attempt_number ?? null;
    return severalAttempts && number !== null ? `attempt ${number}` : null;
  };
  const size = (file: FileOfJob) => (file.size_bytes === null ? null : formatBytes(file.size_bytes));
  const join = (...parts: Array<string | null>) => parts.filter((part) => part !== null).join(" · ");

  let picture: ReactNode = null;
  if (screenshot && !screenshot.download_withheld) {
    const source = screenshot.attempt;
    const number = source?.attempt_number ?? null;
    const moment =
      source?.status === "FAILED" || source?.status === "TIMED_OUT" ? "at the moment of the failure" : "at the end of the run";
    const caption = `Screenshot ${moment}${number === null ? "" : `, attempt ${number}`}.`;
    const image = (
      <>
        {/* next/image would fetch, store and resize the file on the server. "lazy" also keeps React from adding a
            preload for the picture, which could be a second, audited request. */}
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img key={screenshot.id} className="shot" src={filePath(jobId, screenshot)} alt={caption} loading="lazy" />
        <p className="note">{caption}</p>
      </>
    );
    picture = failed ? (
      image
    ) : (
      <details className="shots">
        <summary>{`Screenshot at the end${size(screenshot) === null ? "" : ` (${size(screenshot)})`}`}</summary>
        {image}
        <p>
          <a className={buttonVariants()} href={filePath(jobId, screenshot)}>
            Open full size
          </a>
        </p>
      </details>
    );
  }

  let nothing = "No screenshot is stored.";
  if (stored === null) nothing = "The files could not be loaded.";
  else if (screenshot) nothing = FILE_PROBLEMS.restricted;
  else if (!over) nothing = "Files arrive when a run ends.";

  return (
    <Card>
      <div className="head">
        <h2>{failed ? "What the browser showed" : result ? "Result and files" : "Files"}</h2>
        {failed && screenshot && picture !== null ? (
          <a className={buttonVariants()} href={filePath(jobId, screenshot)}>
            Open full size
          </a>
        ) : null}
      </div>
      {result ? (
        <FileRow title="Result" note={<span data-testid="result-note">{result.note}</span>} className="border-t-0 pt-0">
          {result.open ? (
            <a className={buttonVariants()} href={`/jobs/${jobId}/result`}>
              Show the result
            </a>
          ) : null}
        </FileRow>
      ) : null}
      {picture}
      {picture === null ? (
        <p className="muted" data-testid="no-picture">
          {nothing}
        </p>
      ) : null}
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
                {join(size(trace), of(trace))}. Can hold passwords and cookies, so it needs a permission of its own. Opens on
                your own PC: <code>playwright show-trace</code>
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
    </Card>
  );
}
