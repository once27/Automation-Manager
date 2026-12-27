import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { cache, type ReactNode } from "react";
import { ProblemPanel } from "../../../components/problem";
import { buttonVariants } from "../../../components/ui/button";
import { Card } from "../../../components/ui/card";
import { apiGet } from "../../../lib/api";
import { isMissing, isUuid, shortId, whole } from "../../../lib/format";
import { parseJob, parseJobResult } from "../../../lib/guards";
import { loginMode } from "../../../lib/hosts";
import { API_TOO_OLD, MAX_CHARACTERS, MAX_VALUES, readResult, withoutValues, type ResultValue, type Told } from "../../../lib/result";

// The only page that asks for a result, and only when somebody opens it: links to it are plain <a>, so that nothing
// fetches it ahead, and it does not refresh itself (`refreshesItself`). The API decides who may see the result.
// What it holds is untrusted: it is drawn as text, by server components only, and never as a link.

// The title and the page read the same record; `cache` makes that one request per view.
const getJob = cache((id: string) => apiGet(`/api/v1/jobs/${id}`, {}, parseJob));

export async function generateMetadata({ params }: PageProps<"/jobs/[id]/result">): Promise<Metadata> {
  const { id } = await params;
  if (!isUuid(id)) return { title: "Not found" };
  const job = await getJob(id);
  return { title: !job.ok && job.problem.kind === "not_found" ? "Not found" : `Result of job ${shortId(id)}` };
}

export default async function ResultPage({ params }: PageProps<"/jobs/[id]/result">) {
  const { id } = await params;
  if (!isUuid(id)) notFound();
  const [job, result] = await Promise.all([getJob(id), apiGet(`/api/v1/jobs/${id}/result`, {}, parseJobResult)]);
  if (!job.ok && job.problem.kind === "not_found") notFound();
  if (!result.ok && result.problem.code === "JOB_NOT_FOUND") notFound();
  const name =
    job.ok && !isMissing(job.data.workflow_name) ? `${job.data.workflow_name} ${job.data.workflow_version ?? ""}`.trim() : null;

  let content: ReactNode;
  if (!result.ok) {
    // The job is there, so it is the address of its result that this API does not know.
    content = result.problem.kind === "not_found" ? <Words id={id} words={API_TOO_OLD} /> : <ProblemPanel problem={result.problem} />;
  } else {
    const login = loginMode(process.env).kind === "oidc";
    const words = withoutValues(result.data, login);
    content = words ? (
      <Words id={id} words={words} />
    ) : (
      <Values found={readResult(result.data.values ?? {})} restricted={result.data.result_access === "restricted"} login={login} />
    );
  }

  return (
    <>
      <p className="eyebrow crumbs">
        <Link href="/jobs">Jobs</Link> / <Link href={`/jobs/${id}`}>{shortId(id)}</Link> / Result
      </p>
      <h1>Result</h1>
      {name === null ? null : (
        <p className="muted" data-testid="result-of">
          {name}
        </p>
      )}
      {/* "still" also hides the header's note that pages refresh themselves. */}
      <div className="stack still">{content}</div>
    </>
  );
}

function Words({ id, words }: Readonly<{ id: string; words: Told }>) {
  return (
    <Card>
      <p className="told" data-testid="result-told">
        {words.told}
      </p>
      {words.lead ? (
        <p className="lead">
          <span data-testid="result-lead">{words.lead}</span>
          {words.command ? (
            <>
              {" "}
              <code>{words.command}</code>.
            </>
          ) : null}
        </p>
      ) : null}
      <p className="mt-4">
        <Link className={buttonVariants()} href={`/jobs/${id}`}>
          Back to the job
        </Link>
      </p>
      <p className="note">This page is loaded once and does not refresh.</p>
    </Card>
  );
}

function Values({
  found: { shown, total },
  restricted,
  login,
}: Readonly<{ found: ReturnType<typeof readResult>; restricted: boolean; login: boolean }>) {
  const isPart = total > shown.length || shown.some((value) => value.cut);
  return (
    <Card>
      <p data-testid="result-source">
        Returned by the workflow. It can hold text from a web page: treat it as untrusted.
      </p>
      {restricted ? (
        <p data-testid="result-restricted">
          {login
            ? "Restricted: only people with the right “result:read” see this."
            : "Restricted: it is shown because the dashboard’s key has the right “result:read”. Everybody who opens this dashboard can see it."}
        </p>
      ) : null}
      {isPart ? (
        <p className="note" role="status" data-testid="result-part">
          {total > shown.length ? `Only the first ${MAX_VALUES} of ${whole(total)} values are shown. ` : ""}
          The whole result is in the API.
        </p>
      ) : null}
      <dl className="mt-4 grid gap-4">
        {shown.map((value, index) => (
          <div key={index} className="min-w-0">
            <dt className="wrap-anywhere" data-testid="result-name">
              {value.name.trim() === "" ? "(no name)" : value.name}
            </dt>
            <OneValue value={value} />
          </div>
        ))}
      </dl>
      <p className="note mt-4">Addresses are shown as text and cannot be clicked. This page is loaded once and does not refresh.</p>
    </Card>
  );
}

function OneValue({ value: { text, json, cut, rounded } }: Readonly<{ value: ResultValue }>) {
  return (
    <dd>
      {text === null || text === "" ? (
        <span className="muted" data-testid="result-value">
          {text === null ? "no value" : "empty text"}
        </span>
      ) : json ? (
        <pre data-testid="result-value">{text}</pre>
      ) : (
        <span className="whitespace-pre-wrap" data-testid="result-value">
          {text}
        </span>
      )}
      {cut ? (
        <span className="note block" data-testid="result-cut">
          {`Cut after ${whole(MAX_CHARACTERS)} characters.`}
        </span>
      ) : null}
      {rounded ? (
        <span className="note block" data-testid="result-rounded">
          {json
            ? `Whole numbers above ${whole(Number.MAX_SAFE_INTEGER)} may not be exact here; read them through the API.`
            : "This number may not be exact here; read it through the API."}
        </span>
      ) : null}
    </dd>
  );
}
