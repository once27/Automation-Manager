import type { Metadata } from "next";
import Link from "next/link";
import { EnabledBadge } from "../components/enabled";
import { PageHead } from "../components/page-head";
import { ProblemPanel } from "../components/problem";
import { Tile } from "../components/tile";
import { Time } from "../components/time";
import { buttonVariants } from "../components/ui/button";
import { Value } from "../components/value";
import { apiGet } from "../lib/api";
import { currentTimeMs, isUuid, label, pageSlice, parseOffset } from "../lib/format";
import { parseWorkflowDetail, parseWorkflowPage } from "../lib/guards";
import type { WorkflowSummary, WorkflowVersion } from "../lib/types";
import { afterFailure, leadingVersion, versionCount, whoSees, workflowsSay } from "../lib/workflow-words";

export const metadata: Metadata = { title: "Workflows" };

const PAGE_SIZE = 50;
/** The list has no versions, and each workflow's own cost a call at every refresh: only while there are this few. */
const WITH_VERSIONS = 12;

function href(offset: number): string {
  return offset > 0 ? `/workflows?offset=${offset}` : "/workflows";
}

/** The versions by workflow id. One that could not be read is left out, and its row says so. */
async function readVersions(shown: WorkflowSummary[]): Promise<Map<string, WorkflowVersion[]>> {
  const known = shown.filter(({ id }) => isUuid(id));
  const found = await Promise.all(known.map(({ id }) => apiGet(`/api/v1/workflows/${id}`, {}, parseWorkflowDetail)));
  return new Map(found.flatMap((one, index) => (one.ok ? [[known[index].id, one.data.versions]] : [])));
}

export default async function WorkflowsPage({ searchParams }: PageProps<"/workflows">) {
  const offset = parseOffset((await searchParams).offset);
  // One row more than a page is requested: it proves that a next page exists, so the last page is never empty.
  const result = await apiGet("/api/v1/workflows", { limit: PAGE_SIZE + 1, offset }, parseWorkflowPage);
  if (!result.ok) {
    return (
      <>
        <PageHead title="Workflows" />
        <div className="page">
          <ProblemPanel problem={result.problem} />
        </div>
      </>
    );
  }
  const { shown, hasMore } = pageSlice(result.data.items, PAGE_SIZE);
  const all = offset === 0 && !hasMore;
  const versions = all && shown.length <= WITH_VERSIONS ? await readVersions(shown) : null;
  const now = currentTimeMs();

  return (
    <>
      <PageHead title="Workflows" say={workflowsSay(shown, all)} />
      <div className="entry-list">
        {shown.length === 0 ? (
          <div className="pane entry-none">
            <h2 className="entry-name">{offset > 0 ? "No workflows on this page" : "No workflows are registered yet"}</h2>
            {offset > 0 ? null : (
              <>
                <p>
                  A workflow is a program that drives a browser, for example to open a page and read something from it. Every
                  job names the workflow that it wants to have run.
                </p>
                <p data-testid="no-workflows">
                  Whoever has the right “workflow:write” registers one through the API (POST /api/v1/workflows), by its name and
                  first version. That does not bring its code to the workers: a worker runs only the workflows it was installed
                  with.
                </p>
              </>
            )}
          </div>
        ) : (
          <ul className="entry-rows">
            {shown.map((workflow) => (
              <OneWorkflow key={workflow.id} workflow={workflow} versions={versions && (versions.get(workflow.id) ?? "unread")} now={now} />
            ))}
          </ul>
        )}
        {offset > 0 || hasMore ? (
          <div className="entry-foot">
            <p className="paging">
              {offset > 0 ? (
                <Link className={buttonVariants()} href={href(Math.max(0, offset - PAGE_SIZE))}>
                  Previous
                </Link>
              ) : null}
              {hasMore ? (
                <Link className={buttonVariants()} href={href(offset + PAGE_SIZE)}>
                  Next
                </Link>
              ) : null}
            </p>
          </div>
        ) : null}
        {versions === null && shown.length > 0 ? <p className="entry-foot">Open a workflow to see its versions.</p> : null}
      </div>
    </>
  );
}

/** `versions` is null when the page does not ask for them. */
function OneWorkflow({
  workflow,
  versions,
  now,
}: Readonly<{ workflow: WorkflowSummary; versions: WorkflowVersion[] | "unread" | null; now: number }>) {
  const name = label(workflow.name, workflow.id);
  return (
    <li className={`entry-row flow-row${workflow.enabled === false ? " entry-over" : ""}`}>
      <Tile name={workflow.name} size="large" />
      <div className="entry-main">
        <h2 className="entry-name">
          <Link href={`/workflows/${encodeURIComponent(workflow.id)}`}>{name}</Link>
        </h2>
        <p className="entry-state">
          <EnabledBadge enabled={workflow.enabled} testid="workflow-enabled" />
        </p>
        {workflow.enabled === false ? <p className="entry-say">No new job can use any of its versions.</p> : null}
      </div>
      <dl className="flow-version">
        {versions === null ? null : <Newest versions={versions} />}
        <div>
          <dt>Created</dt>
          <dd>
            <Time value={workflow.created_at} now={now} />
          </dd>
        </div>
      </dl>
      <div className="flow-jobs">
        {/* The jobs page ignores a filter that is not a UUID and would show every job. */}
        {isUuid(workflow.id) ? (
          <Link className={buttonVariants()} href={`/jobs?workflow_id=${workflow.id}`} aria-label={`View jobs of ${name}`}>
            View jobs
          </Link>
        ) : (
          <Value value={null} />
        )}
      </div>
    </li>
  );
}

function Newest({ versions }: Readonly<{ versions: WorkflowVersion[] | "unread" }>) {
  if (versions === "unread") return <NoVersion why="Its versions could not be read." />;
  const lead = leadingVersion(versions);
  if (lead === undefined) return <NoVersion why="It has no versions." />;
  return (
    <>
      <div>
        <dt>{lead.enabled ? "Newest enabled version" : "Newest version"}</dt>
        <dd>
          <span className="flow-number" data-testid="flow-version">
            <Value value={lead.version} />
          </span>
          <span className="sub">{versionCount(versions)}</span>
        </dd>
      </div>
      <div>
        <dt>When a run fails or is lost</dt>
        <dd data-testid="flow-repeat">
          <Value value={afterFailure(lead.retry_safe)} />
        </dd>
      </div>
      <div>
        <dt>Who sees results</dt>
        <dd>
          <Value value={whoSees(lead.result_access)} />
        </dd>
      </div>
    </>
  );
}

function NoVersion({ why }: Readonly<{ why: string }>) {
  return (
    <div>
      <dt>Newest version</dt>
      <dd>{why}</dd>
    </div>
  );
}
