import type { Metadata } from "next";
import Link from "next/link";
import { KeyAnswers, SessionActions } from "../components/key-answers";
import { PageHead } from "../components/page-head";
import { ProblemPanel } from "../components/problem";
import { SessionLife } from "../components/session-life";
import { StateWord } from "../components/state-word";
import { Tile } from "../components/tile";
import { Value } from "../components/value";
import type { Offer } from "../lib/actions";
import { apiGet } from "../lib/api";
import {
  API_TOO_OLD,
  NONE_YET,
  WHAT_IT_IS,
  firstOf,
  hasEnded,
  orderSessions,
  sessionOffers,
  sessionState,
  sessionsSay,
  siteNames,
} from "../lib/browser-sessions";
import { countLabel, currentTimeMs, isUuid, label, relative, secondsSince } from "../lib/format";
import { parseBrowserSessionPage } from "../lib/guards";
import { reader } from "../lib/session";
import type { BrowserSessionRow } from "../lib/types";

export const metadata: Metadata = { title: "Sessions" };

const LIMIT = 1000;
/** Every row's questions are sent with the page, at each refresh. The rows after these have their buttons on their own page. */
const WITH_BUTTONS = 100;

export default async function SessionsPage() {
  const [found, { person }] = await Promise.all([
    apiGet("/api/v1/sessions", { limit: LIMIT }, parseBrowserSessionPage),
    reader(),
  ]);
  const now = currentTimeMs();
  const rows = found.ok ? orderSessions(found.data.items) : [];
  const may = person !== null && person.scopes.includes("session:write");
  // Null while it is not known who is logged in: then an open question stays, and nobody is told that something changed.
  const offers = (row: BrowserSessionRow, index: number): Offer[] | null =>
    person === null || (may && index >= WITH_BUTTONS) ? null : may ? sessionOffers(row) : [];

  return (
    <>
      <PageHead title="Sessions" say={rows.length > 0 ? sessionsSay(rows, countLabel(rows.length, LIMIT)) : "Saved logins, so that a job can start already signed in."} />
      <div className="entry-list">
        <KeyAnswers testid="session-answers">
          {!found.ok ? (
            <div className="page">
              {found.problem.kind === "not_found" ? <p data-testid="sessions-too-old">{API_TOO_OLD}</p> : <ProblemPanel problem={found.problem} />}
            </div>
          ) : rows.length === 0 ? (
            <div className="pane entry-none">
              <h2 className="entry-name">No login is saved</h2>
              <p data-testid="no-sessions">{NONE_YET}</p>
            </div>
          ) : (
            <ul className="entry-rows">
              {rows.map((row, index) => (
                <OneSession key={row.id} row={row} offers={offers(row, index)} now={now} />
              ))}
            </ul>
          )}
        </KeyAnswers>
        <div className="entry-foot">
          <p data-testid="what-a-session-is">{WHAT_IT_IS}</p>
          {may && rows.length > WITH_BUTTONS ? (
            <p>{`Only the first ${WITH_BUTTONS} have their buttons here. Open one of the others to reset or revoke it.`}</p>
          ) : null}
          {person !== null && !may && rows.length > 0 ? (
            <p data-testid="look-only">{`Only administrators reset and revoke sessions. Your role is ${person.role}.`}</p>
          ) : null}
        </div>
      </div>
    </>
  );
}

function OneSession({ row, offers, now }: Readonly<{ row: BrowserSessionRow; offers: Offer[] | null; now: number }>) {
  const state = sessionState(row.status);
  const name = label(row.name, row.id);
  const kind = row.status === "needs_reset" ? "session-row session-broken" : hasEnded(row.status) ? "session-row entry-over" : "session-row";
  return (
    <li className={`entry-row ${kind}`}>
      <Tile name={row.workflows?.[0] ?? null} size="large" />
      <div className="entry-main">
        <h2 className="entry-name">
          {isUuid(row.id) ? (
            <Link href={`/sessions/${row.id}`} data-testid="session-name">
              {name}
            </Link>
          ) : (
            <span data-testid="session-name">{name}</span>
          )}
        </h2>
        <p className="entry-state">
          <StateWord tone={state.tone} testid="session-state">
            {state.word}
          </StateWord>
        </p>
        <p className="entry-say">
          {lastly(row, now)}
          {row.current_job_id !== null && isUuid(row.current_job_id) ? (
            <>
              {" "}
              <Link href={`/jobs/${row.current_job_id}`}>See that job</Link>
            </>
          ) : null}
        </p>
      </div>
      <dl className="entry-part">
        <div>
          <dt>Opens</dt>
          <dd data-testid="session-websites">
            <Value value={row.origins && siteNames(row.origins)} />
          </dd>
        </div>
        <div>
          <dt>Used by</dt>
          <dd>
            <Value value={row.workflows && firstOf(row.workflows)} />
          </dd>
        </div>
      </dl>
      <SessionLife row={row} now={now} />
      <SessionActions id={row.id} name={name} offers={offers} />
    </li>
  );
}

/** One sentence under the state: what a reader wants to know next. */
function lastly(row: BrowserSessionRow, now: number): string {
  const ago = (at: string | null) => {
    const seconds = secondsSince(at, now);
    return seconds === null ? null : relative(seconds);
  };
  if (row.status === "needs_reset") {
    const failed = ago(row.restore_failed_at);
    return `A run could not open the saved login${failed ? ` ${failed}` : ""}. Jobs that name it are refused.${row.current_job_id === null ? "" : " A job still has it."}`;
  }
  if (row.status === "in_use") return "One job has it. Others wait for it.";
  if (row.status === "revoked") {
    const revoked = ago(row.revoked_at);
    return `Revoked${revoked ? ` ${revoked}` : ""}.${row.current_job_id === null ? "" : " A job still has it."}`;
  }
  const used = ago(row.last_used_at);
  const last = row.last_used_at === null ? "Never used." : used ? `Last used ${used}.` : "Its last use is not known.";
  return row.status === "available" && row.state_version === null ? `${last} Nothing is saved yet.` : last;
}
