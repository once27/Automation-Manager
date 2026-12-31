import type { Metadata } from "next";
import { headers } from "next/headers";
import Link from "next/link";
import { notFound, redirect } from "next/navigation";
import type { ReactNode } from "react";
import { PageHead } from "../../../../components/page-head";
import { ProblemPanel } from "../../../../components/problem";
import { buttonVariants } from "../../../../components/ui/button";
import { apiGet } from "../../../../lib/api";
import { isFromElsewhere } from "../../../../lib/files";
import { formatBytes, isMissing, isUuid, shortId } from "../../../../lib/format";
import { parseAttemptPage, parseJob } from "../../../../lib/guards";
import { MAX_LINES, readLog } from "../../../../lib/job-log";
import { openStoredFile } from "../../../../lib/stored-file";

// Rendering this page asks for a link to the file, which is audited. So it does not refresh itself
// (`refreshesItself`), nothing may prefetch it (links to it are plain <a>), and its title asks for nothing.
const WHOLE_FILE_MS = 20_000;

export async function generateMetadata({ params }: PageProps<"/jobs/[id]/log/[artifact]">): Promise<Metadata> {
  const { id } = await params;
  return { title: isUuid(id) ? `Log of job ${shortId(id)}` : "Not found" };
}

function Frame({
  id,
  title,
  say,
  action,
  children,
}: Readonly<{ id: string; title: string; say?: string; action?: ReactNode; children: ReactNode }>) {
  return (
    <>
      <PageHead title={title} say={say}>
        {action}
        <span className="crumbs">
          <Link href="/jobs">Jobs</Link> / <Link href={`/jobs/${id}`}>{shortId(id)}</Link> / Log
        </span>
      </PageHead>
      {children}
    </>
  );
}

export default async function LogPage({ params }: PageProps<"/jobs/[id]/log/[artifact]">) {
  const { id, artifact } = await params;
  if (!isUuid(id) || !isUuid(artifact)) notFound();
  if (isFromElsewhere((await headers()).get("sec-fetch-site"))) {
    return (
      <Frame id={id} title="Log">
        <section className="pane still">
          <p data-testid="log-elsewhere">Logs are only opened from the page of their job. Open the log again there.</p>
          <p>
            <Link className={buttonVariants()} href={`/jobs/${id}`}>
              Go to the job
            </Link>
          </p>
        </section>
      </Frame>
    );
  }

  const found = await openStoredFile(id, artifact, AbortSignal.timeout(WHOLE_FILE_MS), "log");
  if (!found.ok) {
    const { failure } = found;
    if (failure.problem === "missing") notFound();
    if ("loginHref" in failure) {
      const message = "Your session has ended. Log in again to go on.";
      return (
        <Frame id={id} title="Log">
          <div className="page">
            <ProblemPanel problem={{ kind: "unauthorized", message, loginHref: failure.loginHref }} />
          </div>
        </Frame>
      );
    }
    redirect(`/jobs/${id}?file=${failure.problem}`);
  }

  const text = await new Response(found.file.body).text().catch(() => null);
  if (text === null) redirect(`/jobs/${id}?file=storage`);
  const [job, attempts] = await Promise.all([
    apiGet(`/api/v1/jobs/${id}`, {}, parseJob),
    apiGet(`/api/v1/jobs/${id}/attempts`, { limit: 1000 }, parseAttemptPage),
  ]);
  const { attemptId } = found.file;
  const number = attempts.ok ? (attempts.data.items.find((item) => item.id === attemptId)?.attempt_number ?? null) : null;
  const name = job.ok && !isMissing(job.data.workflow_name) ? `${job.data.workflow_name} ${job.data.workflow_version ?? ""}`.trim() : null;
  const { lines, more } = readLog(text, formatBytes);

  return (
    <Frame
      id={id}
      title={number === null ? "Log of the run" : `Log of attempt ${number}`}
      say={[name, "worker’s clock, UTC"].filter(Boolean).join(" · ")}
      action={
        <a className={buttonVariants()} href={`/jobs/${id}/files/${artifact}`}>
          Download the file
        </a>
      }
    >
      <section className="pane still">
        <h2 data-testid="log-count">{lines.length + more === 1 ? "1 line" : `${lines.length + more} lines`}</h2>
        {lines.length === 0 ? <p>The log is empty.</p> : null}
        <ol className="log">
          {lines.map((line, index) => (
            <li key={index} className={line.bad ? "bad" : undefined} data-testid="log-line">
              <span className="mono">{line.time}</span>
              <span>
                <b>{line.text}</b>
                {!line.details ? null : <span className="muted">{` · ${line.details}`}</span>}
              </span>
            </li>
          ))}
        </ol>
        {more > 0 ? (
          <p className="note" role="status" data-testid="log-truncated">
            {`Only the first ${MAX_LINES} lines are shown; ${more} more are in the file.`}
          </p>
        ) : null}
        <p className="note">This page is loaded once and does not refresh. Every opening is recorded in the audit log.</p>
      </section>
    </Frame>
  );
}
