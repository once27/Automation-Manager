import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { cache } from "react";
import { Actions } from "../../components/actions";
import { DataTable } from "../../components/data-table";
import { ProblemPanel } from "../../components/problem";
import { Time } from "../../components/time";
import { Badge } from "../../components/ui/badge";
import { Card } from "../../components/ui/card";
import { Value } from "../../components/value";
import { apiGet, type ApiResult } from "../../lib/api";
import { WHAT_IT_IS, hasEnded, runOutcome, sessionOffers, sessionState, stateExplained, timeSpan } from "../../lib/browser-sessions";
import { currentTimeMs, formatUtc, isUuid, label, shortId } from "../../lib/format";
import { parseBrowserSession, parseSessionRunPage, parseWorkerPage } from "../../lib/guards";
import { reader } from "../../lib/session";
import type { BrowserSessionRow, Page, SessionRun } from "../../lib/types";

const RUNS = 100;
const WORKERS = 1000;

// The title and the page read the same record; `cache` makes that one request per view.
const getSession = cache((id: string) => apiGet(`/api/v1/sessions/${id}`, {}, parseBrowserSession));

export async function generateMetadata({ params }: PageProps<"/sessions/[id]">): Promise<Metadata> {
  const { id } = await params;
  if (!isUuid(id)) return { title: "Not found" };
  const found = await getSession(id);
  return { title: !found.ok && found.problem.kind === "not_found" ? "Not found" : `Session ${id}` };
}

export default async function SessionPage({ params }: PageProps<"/sessions/[id]">) {
  const { id } = await params;
  if (!isUuid(id)) notFound();
  const [found, runs, workers, { mode, person }] = await Promise.all([
    getSession(id),
    apiGet(`/api/v1/sessions/${id}/history`, { limit: RUNS }, parseSessionRunPage),
    apiGet("/api/v1/workers", { limit: WORKERS }, parseWorkerPage),
    reader(),
  ]);
  if (!found.ok && found.problem.kind === "not_found") notFound();
  const row = found.ok ? found.data : null;
  const login = mode.kind === "oidc";
  const may = person !== null && person.scopes.includes("session:write");
  const names = new Map((workers.ok ? workers.data.items : []).map((worker) => [worker.id, worker.name]));
  // One tree for every case, with the buttons at the same place: otherwise React would forget an open question, or
  // the answer to the last one, just when the session or the person cannot be read.
  return (
    <>
      <p className="eyebrow crumbs">
        <Link href="/sessions">Sessions</Link> / {shortId(id)}
      </p>
      <h1>{row ? label(row.name, id) : `Session ${id}`}</h1>
      <p className="muted max-w-prose">{WHAT_IT_IS}</p>
      {row ? <State row={row} /> : null}
      {login ? <Actions key={id} offers={row === null || person === null ? null : may ? sessionOffers(row) : []} /> : null}
      <Note role={person?.role ?? null} may={may} mode={mode.kind} />
      <div className="stack">
        {found.ok ? <Facts row={found.data} /> : <ProblemPanel problem={found.problem} />}
        <History runs={runs} names={names} />
      </div>
    </>
  );
}

/** Why there are no buttons here. */
function Note({ role, may, mode }: Readonly<{ role: string | null; may: boolean; mode: string }>) {
  if (mode === "key") {
    return (
      <p className="note" data-testid="look-only">
        This dashboard has no login, so it only looks. An administrator can reset or revoke a session through the API.
      </p>
    );
  }
  if (role === null || may) return null;
  return <p className="note" data-testid="look-only">{`Only administrators reset and revoke sessions. Your role is ${role}.`}</p>;
}

function State({ row }: Readonly<{ row: BrowserSessionRow }>) {
  const state = sessionState(row.status);
  const failed = formatUtc(row.restore_failed_at);
  return (
    <>
      <p>
        <Badge tone={state.tone} data-testid="session-state">
          {state.word}
        </Badge>
      </p>
      <p className={row.status === "needs_reset" ? "warn max-w-prose" : "max-w-prose"} data-testid="session-explained">
        {stateExplained(row) + (row.status === "needs_reset" && failed ? ` This happened at ${failed}.` : "")}
      </p>
      {row.current_job_id === null || !isUuid(row.current_job_id) ? null : (
        <p data-testid="session-job">
          <Link href={`/jobs/${row.current_job_id}`}>{`The job that has it (${shortId(row.current_job_id)})`}</Link>
        </p>
      )}
    </>
  );
}

function List({ items, testid }: Readonly<{ items: string[] | null; testid: string }>) {
  if (items === null) return <Value value={null} />;
  return (
    <ul data-testid={testid}>
      {items.map((item) => (
        <li key={item}>{item}</li>
      ))}
    </ul>
  );
}

function placing({ worker_pool: pool, regions }: BrowserSessionRow): string {
  const where = pool === null ? "Any pool" : `Pool ${pool}`;
  return `${where}, ${regions === null || regions.length === 0 ? "any region" : `region ${regions.join(" or ")}`}`;
}

function Facts({ row }: Readonly<{ row: BrowserSessionRow }>) {
  const now = currentTimeMs();
  return (
    <Card>
      <h2 className="mb-3">About this session</h2>
      <dl className="facts">
        <div>
          <dt>Websites whose login is kept</dt>
          <dd>
            <List items={row.origins} testid="session-websites" />
          </dd>
        </div>
        <div>
          <dt>Workflows that may use it</dt>
          <dd>
            <List items={row.workflows} testid="session-workflows" />
          </dd>
        </div>
        <div>
          <dt>Where its jobs run</dt>
          <dd data-testid="session-placing">
            {placing(row)}
          </dd>
        </div>
        <div>
          <dt>Saved state</dt>
          <dd data-testid="session-version">{row.state_version === null ? "none" : `version ${row.state_version}`}</dd>
        </div>
        <div>
          <dt>Last used</dt>
          <dd>{row.last_used_at === null ? "Never" : <Time value={row.last_used_at} now={now} />}</dd>
        </div>
        {hasEnded(row.status) ? null : (
          <>
            <div>
              <dt>Ends if not used by</dt>
              <dd data-testid="session-idle">
                {row.idle_expires_at === null ? (
                  row.current_job_id === null ? "no date is given" : "no date while a job has it"
                ) : (
                  <>
                    <Value value={formatUtc(row.idle_expires_at)} />
                    <span className="sub">{`after ${timeSpan(row.idle_timeout_seconds) ?? "a set time"} without a job`}</span>
                  </>
                )}
              </dd>
            </div>
            <div>
              <dt>Ends at the latest</dt>
              <dd>
                <Value value={formatUtc(row.expires_at)} />
              </dd>
            </div>
          </>
        )}
        {row.revoked_at === null ? null : (
          <div>
            <dt>Revoked</dt>
            <dd>
              <Time value={row.revoked_at} now={now} />
            </dd>
          </div>
        )}
        <div>
          <dt>Made</dt>
          <dd>
            <Time value={row.created_at} now={now} />
          </dd>
        </div>
      </dl>
    </Card>
  );
}

function History({ runs, names }: Readonly<{ runs: ApiResult<Page<SessionRun>>; names: Map<string, string | null> }>) {
  if (!runs.ok) return <ProblemPanel problem={runs.problem} />;
  const { items } = runs.data;
  const now = currentTimeMs();
  if (items.length === 0) {
    return (
      <Card>
        <h2>History</h2>
        <p data-testid="no-runs">No job has used it yet. Runs of jobs that have since been deleted are not listed.</p>
      </Card>
    );
  }
  return (
    <>
      <DataTable caption="History: the runs that had this session, newest first" columns={["Job", "Worker", "From", "Until", "Started with", "What happened"]}>
        {items.map((run) => (
          <tr key={`${run.job_id} ${run.created_at}`}>
            <td>{isUuid(run.job_id) ? <Link href={`/jobs/${run.job_id}`}>{shortId(run.job_id)}</Link> : <Value value={null} />}</td>
            <td>
              {run.worker_id !== null && isUuid(run.worker_id) ? (
                <Link href={`/workers/${run.worker_id}`}>{label(names.get(run.worker_id), run.worker_id)}</Link>
              ) : (
                <Value value={null} />
              )}
            </td>
            <td>
              <Time value={run.created_at} now={now} />
            </td>
            <td>{run.released_at === null ? "still going" : <Time value={run.released_at} now={now} />}</td>
            <td>{run.base_version === null ? "no saved state" : `version ${run.base_version}`}</td>
            <td>
              <div className="max-w-xs wrap-break-word" data-testid="run-outcome">
                {runOutcome(run)}
              </div>
            </td>
          </tr>
        ))}
      </DataTable>
      {items.length >= RUNS ? <p className="note">{`Only the newest ${RUNS} runs are shown.`}</p> : null}
    </>
  );
}
