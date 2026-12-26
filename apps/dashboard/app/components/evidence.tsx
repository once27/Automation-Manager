import type { ReactNode } from "react";
import { fileKind, type FileKind } from "../lib/files";
import { formatBytes, isUuid } from "../lib/format";
import type { JobArtifact, JobAttempt } from "../lib/types";
import { buttonVariants } from "./ui/button";
import { Card } from "./ui/card";

// Every link here is a plain <a>, never <Link>: opening a file writes an audit entry, so nothing may be fetched ahead.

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

function FileRow({ title, note, children }: Readonly<{ title: string; note: ReactNode; children: ReactNode }>) {
  return (
    <div className="file">
      <div>
        <b>{title}</b>
        <span className="sub">{note}</span>
      </div>
      {children}
    </div>
  );
}

/**
 * The newest screenshot, log and recording of a job. The screenshot of a failed job is in view, any other one is
 * fetched when its part is opened. React keeps the <img> when the page refreshes itself, so it is fetched once.
 */
export function Evidence({
  jobId,
  files: stored,
  severalAttempts,
  failed,
  over,
}: Readonly<{
  jobId: string;
  /** Null when they could not be loaded. */
  files: FileOfJob[] | null;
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
  if (screenshot) {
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
  else if (!over) nothing = "Files arrive when a run ends.";

  return (
    <Card>
      <div className="head">
        <h2>{failed ? "What the browser showed" : "Files"}</h2>
        {failed && screenshot ? (
          <a className={buttonVariants()} href={filePath(jobId, screenshot)}>
            Open full size
          </a>
        ) : null}
      </div>
      {picture}
      {picture === null ? <p className="muted">{nothing}</p> : null}
      {log ? (
        <FileRow title="Log of the run" note={join("readable here", of(log))}>
          <a className={buttonVariants()} href={`/jobs/${jobId}/log/${log.id}`}>
            Read the log
          </a>
        </FileRow>
      ) : null}
      {trace ? (
        <FileRow
          title="Recording (Playwright trace)"
          note={
            <>
              {join(size(trace), of(trace))}. Can hold passwords and cookies, so it needs a permission of its own. Opens on
              your own PC: <code>playwright show-trace</code>
            </>
          }
        >
          <a className={buttonVariants()} href={filePath(jobId, trace)}>
            Download
          </a>
        </FileRow>
      ) : null}
    </Card>
  );
}
