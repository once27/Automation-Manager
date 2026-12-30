import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { cache } from "react";
import { DataTable } from "../../components/data-table";
import { EnabledBadge } from "../../components/enabled";
import { PageHead } from "../../components/page-head";
import { ProblemPanel } from "../../components/problem";
import { Tile } from "../../components/tile";
import { Time } from "../../components/time";
import { buttonVariants } from "../../components/ui/button";
import { Value } from "../../components/value";
import { apiGet } from "../../lib/api";
import { currentTimeMs, isUuid, label, shortId } from "../../lib/format";
import { parseWorkflowDetail } from "../../lib/guards";
import { afterFailure, leadingVersion, whoSees, workflowAnswer } from "../../lib/workflow-words";

// The title and the page read the same record; `cache` makes that one request per view.
const getWorkflow = cache((id: string) => apiGet(`/api/v1/workflows/${id}`, {}, parseWorkflowDetail));

export async function generateMetadata({ params }: PageProps<"/workflows/[id]">): Promise<Metadata> {
  const { id } = await params;
  if (!isUuid(id)) return { title: "Not found" };
  // Only a workflow that does not exist is titled "Not found"; after any other error the tab keeps the id.
  const result = await getWorkflow(id);
  return { title: !result.ok && result.problem.kind === "not_found" ? "Not found" : `Workflow ${id}` };
}

export default async function WorkflowPage({ params }: PageProps<"/workflows/[id]">) {
  const { id } = await params;
  if (!isUuid(id)) notFound();
  const result = await getWorkflow(id);
  if (!result.ok) {
    if (result.problem.kind === "not_found") notFound();
    return (
      <>
        <PageHead title={`Workflow ${id}`} />
        <div className="page">
          <ProblemPanel problem={result.problem} />
        </div>
      </>
    );
  }
  const workflow = result.data;
  const { versions } = workflow;
  const lead = leadingVersion(versions);
  const now = currentTimeMs();

  return (
    <>
      <p className="crumbs entry-crumbs">
        <Link href="/workflows">Workflows</Link> / {shortId(id)}
      </p>
      <section className="pane entry-hero">
        <Tile name={workflow.name} size="large" />
        <div className="entry-main">
          <h1>{label(workflow.name, workflow.id)}</h1>
          <p className="entry-state">
            <EnabledBadge enabled={workflow.enabled} testid="workflow-enabled" />
          </p>
          <p className="entry-answer" data-testid="workflow-answer">
            {workflowAnswer(workflow, versions)}
          </p>
          {workflow.enabled === false ? (
            <p className="entry-why" data-testid="workflow-disabled-note">
              This workflow is disabled. No new job can be submitted for any of its versions, even one marked enabled.
            </p>
          ) : null}
        </div>
        <dl className="flow-version">
          {lead ? (
            <>
              <div>
                <dt>{lead.enabled ? "Newest enabled version" : "Newest version"}</dt>
                <dd>
                  <span className="flow-number">
                    <Value value={lead.version} />
                  </span>
                </dd>
              </div>
              <div>
                <dt>When a run fails or is lost</dt>
                <dd>
                  <Value value={afterFailure(lead.retry_safe)} />
                </dd>
              </div>
            </>
          ) : null}
        </dl>
        <div className="flow-jobs">
          <Link className={buttonVariants({ kind: "main" })} href={`/jobs?workflow_id=${encodeURIComponent(workflow.id)}`}>
            View jobs
          </Link>
        </div>
      </section>
      <div className="split">
        <div className="pane entry-table">
          <DataTable caption="Versions" columns={["Version", "State", "Retry-safe", "Who sees results", "Created"]}>
            {versions.map((version) => (
              <tr key={version.id}>
                <td className="flow-number" data-testid="version-name">
                  <Value value={version.version} />
                </td>
                <td>
                  <EnabledBadge enabled={version.enabled} testid="version-enabled" />
                </td>
                <td data-testid="version-retry-safe">
                  <Value value={version.retry_safe === null ? null : version.retry_safe ? "Yes" : "No"} />
                </td>
                <td data-testid="version-result-access">
                  <Value value={whoSees(version.result_access)} />
                </td>
                <td>
                  <Time value={version.created_at} now={now} />
                </td>
              </tr>
            ))}
          </DataTable>
          {versions.length === 0 ? <p>This workflow has no versions.</p> : null}
        </div>
        <aside>
          <h2 className="entry-title">About this workflow</h2>
          <dl className="entry-facts">
            <div>
              <dt>ID</dt>
              <dd className="mono" data-testid="workflow-id">
                {workflow.id}
              </dd>
            </div>
            <div>
              <dt>Created</dt>
              <dd>
                <Time value={workflow.created_at} now={now} />
              </dd>
            </div>
          </dl>
          <p className="note entry-what">
            Only a retry-safe version is run again by itself after a failed or lost run. Restricted results
            are shown only to people and keys that may see them.
          </p>
        </aside>
      </div>
    </>
  );
}
