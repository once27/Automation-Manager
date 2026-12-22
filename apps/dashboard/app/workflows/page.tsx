import type { Metadata } from "next";
import Link from "next/link";
import { DataTable } from "../components/data-table";
import { EnabledBadge } from "../components/enabled";
import { ProblemPanel } from "../components/problem";
import { Time } from "../components/time";
import { buttonVariants } from "../components/ui/button";
import { Value } from "../components/value";
import { apiGet } from "../lib/api";
import { currentTimeMs, isUuid, label, pageSlice, parseOffset } from "../lib/format";
import { parseWorkflowPage } from "../lib/guards";

export const metadata: Metadata = { title: "Workflows" };

const PAGE_SIZE = 50;

function href(offset: number): string {
  return offset > 0 ? `/workflows?offset=${offset}` : "/workflows";
}

export default async function WorkflowsPage({ searchParams }: PageProps<"/workflows">) {
  const offset = parseOffset((await searchParams).offset);
  // One row more than a page is requested: it proves that a next page exists, so the last page is never empty.
  const result = await apiGet("/api/v1/workflows", { limit: PAGE_SIZE + 1, offset }, parseWorkflowPage);
  if (!result.ok) {
    return (
      <>
        <h1>Workflows</h1>
        <ProblemPanel problem={result.problem} />
      </>
    );
  }
  const { shown, hasMore } = pageSlice(result.data.items, PAGE_SIZE);
  const now = currentTimeMs();

  return (
    <>
      <h1>Workflows</h1>
      <div className="stack">
        <DataTable caption="Workflows" columns={["Name", "State", "Created", "Jobs"]}>
          {shown.map((workflow) => {
            const name = label(workflow.name, workflow.id);
            return (
              <tr key={workflow.id}>
                <td>
                  <span className="name" title={name}>
                    <Link href={`/workflows/${encodeURIComponent(workflow.id)}`}>{name}</Link>
                  </span>
                </td>
                <td>
                  <EnabledBadge enabled={workflow.enabled} testid="workflow-enabled" />
                </td>
                <td>
                  <Time value={workflow.created_at} now={now} />
                </td>
                <td>
                  {/* The jobs page ignores a filter that is not a UUID and would show every job. */}
                  {isUuid(workflow.id) ? (
                    <Link href={`/jobs?workflow_id=${workflow.id}`} aria-label={`View jobs of ${name}`}>
                      View jobs
                    </Link>
                  ) : (
                    <Value value={null} />
                  )}
                </td>
              </tr>
            );
          })}
        </DataTable>
        {shown.length === 0 ? (
          <p>{offset > 0 ? "No workflows on this page." : "No workflows are registered."}</p>
        ) : null}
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
    </>
  );
}
