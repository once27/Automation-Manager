import type { Metadata } from "next";
import Link from "next/link";
import { DataTable } from "../components/data-table";
import { ProblemPanel } from "../components/problem";
import { Time } from "../components/time";
import { Badge } from "../components/ui/badge";
import { Value } from "../components/value";
import { apiGet } from "../lib/api";
import { API_TOO_OLD, NONE_YET, WHAT_IT_IS, hasEnded, nextEnd, sessionState } from "../lib/browser-sessions";
import { countLabel, currentTimeMs, formatUtc, isUuid, label } from "../lib/format";
import { parseBrowserSessionPage } from "../lib/guards";

export const metadata: Metadata = { title: "Sessions" };

const LIMIT = 1000;
const TEXT = "max-w-xs wrap-break-word";

export default async function SessionsPage() {
  const found = await apiGet("/api/v1/sessions", { limit: LIMIT }, parseBrowserSessionPage);
  const now = currentTimeMs();
  const items = found.ok ? found.data.items : [];

  return (
    <>
      <h1>{found.ok ? `Sessions (${countLabel(items.length, LIMIT)})` : "Sessions"}</h1>
      <p className="muted max-w-prose" data-testid="what-a-session-is">
        {WHAT_IT_IS}
      </p>
      <div className="stack">
        {!found.ok ? (
          found.problem.kind === "not_found" ? (
            <p data-testid="sessions-too-old">{API_TOO_OLD}</p>
          ) : (
            <ProblemPanel problem={found.problem} />
          )
        ) : items.length === 0 ? (
          <p data-testid="no-sessions">{NONE_YET}</p>
        ) : (
          <DataTable caption="Browser sessions" columns={["Name", "State", "Websites", "Workflows", "Last used", "Ends"]}>
            {items.map((row) => {
              const state = sessionState(row.status);
              return (
                <tr key={row.id}>
                  <td>
                    <div className={TEXT}>
                      {isUuid(row.id) ? (
                        <Link href={`/sessions/${row.id}`} data-testid="session-name">
                          {label(row.name, row.id)}
                        </Link>
                      ) : (
                        <span data-testid="session-name">{label(row.name, row.id)}</span>
                      )}
                    </div>
                  </td>
                  <td>
                    <Badge tone={state.tone} data-testid="session-state">
                      {state.word}
                    </Badge>
                    {row.status === "needs_reset" ? <span className="sub">A run could not open the saved state.</span> : null}
                  </td>
                  <td>
                    <div className={TEXT} data-testid="session-websites">
                      <Value value={row.origins && row.origins.join(", ")} />
                    </div>
                  </td>
                  <td>
                    <div className={TEXT}>
                      <Value value={row.workflows && row.workflows.join(", ")} />
                    </div>
                  </td>
                  <td>{row.last_used_at === null ? "Never" : <Time value={row.last_used_at} now={now} />}</td>
                  <td data-testid="session-ends">
                    {hasEnded(row.status) ? (
                      "Has ended"
                    ) : (
                      <>
                        <Value value={formatUtc(nextEnd(row).at)} />
                        <span className="sub">{nextEnd(row).why}</span>
                      </>
                    )}
                  </td>
                </tr>
              );
            })}
          </DataTable>
        )}
      </div>
    </>
  );
}
