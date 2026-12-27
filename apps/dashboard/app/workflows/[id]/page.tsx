import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { cache } from "react";
import { DataTable } from "../../components/data-table";
import { EnabledBadge } from "../../components/enabled";
import { ProblemPanel } from "../../components/problem";
import { Time } from "../../components/time";
import { Card } from "../../components/ui/card";
import { Value } from "../../components/value";
import { apiGet } from "../../lib/api";
import { currentTimeMs, isUuid, label, shortId } from "../../lib/format";
import { parseWorkflowDetail } from "../../lib/guards";
import type { ResultAccess } from "../../lib/types";

/** Who sees the results and screenshots of a version. A dash stands for an answer this dashboard does not know. */
const WHO_SEES: Record<ResultAccess, string | null> = {
  not_said: "Not said yet",
  job_readers: "Everybody who sees jobs",
  restricted: "Restricted",
  other: null,
};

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
        <h1>Workflow {id}</h1>
        <ProblemPanel problem={result.problem} />
      </>
    );
  }
  const workflow = result.data;
  const now = currentTimeMs();

  return (
    <>
      <p className="eyebrow crumbs">
        <Link href="/">Overview</Link> / <Link href="/workflows">Workflows</Link> / {shortId(id)}
      </p>
      <h1>{label(workflow.name, workflow.id)}</h1>
      <p>
        <EnabledBadge enabled={workflow.enabled} testid="workflow-enabled" />
      </p>
      {workflow.enabled === false ? (
        <p className="warn" data-testid="workflow-disabled-note">
          This workflow is disabled. No new job can be submitted for any of its versions, even one marked enabled.
        </p>
      ) : null}

      <div className="stack">
        <Card>
          <dl className="facts">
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
            <div>
              <dt>Jobs</dt>
              <dd>
                <Link href={`/jobs?workflow_id=${encodeURIComponent(workflow.id)}`}>View jobs</Link>
              </dd>
            </div>
          </dl>
        </Card>
        <DataTable caption="Versions" columns={["Version", "State", "Retry-safe", "Who sees results", "Created"]}>
          {workflow.versions.map((version) => (
            <tr key={version.id}>
              <td data-testid="version-name">
                <Value value={version.version} />
              </td>
              <td>
                <EnabledBadge enabled={version.enabled} testid="version-enabled" />
              </td>
              <td data-testid="version-retry-safe">
                <Value value={version.retry_safe === null ? null : version.retry_safe ? "Yes" : "No"} />
              </td>
              <td data-testid="version-result-access">
                <Value value={version.result_access === null ? null : WHO_SEES[version.result_access]} />
              </td>
              <td>
                <Time value={version.created_at} now={now} />
              </td>
            </tr>
          ))}
        </DataTable>
        {workflow.versions.length === 0 ? <p>This workflow has no versions.</p> : null}
      </div>
    </>
  );
}
