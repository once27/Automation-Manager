import Link from "next/link";
import { formatDuration, isUuid, secondsSince, shortId, statusWord } from "../lib/format";
import type { JobSummary } from "../lib/types";
import { Badge } from "./ui/badge";
import { Card } from "./ui/card";
import { Value } from "./value";

/**
 * The oldest queued job and why jobs wait. `reasons` holds labels, never the API's text; null means they are not
 * known, and then only the oldest job is shown.
 */
export function Waiting({
  oldest,
  reasons,
  now,
}: Readonly<{ oldest: JobSummary | undefined; reasons: Array<{ label: string; count: number }> | null; now: number }>) {
  const waiting = reasons?.reduce((sum, { count }) => sum + count, 0) ?? 0;
  const age = oldest ? secondsSince(oldest.created_at, now) : null;

  return (
    <div className="split">
      <Card>
        <h2 className="eyebrow">Oldest queued job</h2>
        {oldest ? (
          <>
            <div className="huge">
              <Value value={age === null ? null : formatDuration(age)} />
            </div>
            <p className="note">since it was created</p>
            <p>
              {isUuid(oldest.id) ? (
                <Link className="mono" href={`/jobs/${oldest.id}`}>
                  {shortId(oldest.id)}
                </Link>
              ) : (
                <span className="mono">{shortId(oldest.id)}</span>
              )}{" "}
              · <Value value={oldest.workflow_name} /> <Value value={oldest.workflow_version} />{" "}
              <Badge>{statusWord("QUEUED")}</Badge>
            </p>
          </>
        ) : (
          <p>No jobs waiting</p>
        )}
      </Card>
      {reasons ? (
        <Card>
          <h2>Why jobs are waiting</h2>
          {reasons.map(({ label, count }) => (
            <div className="reason" key={label}>
              <span data-testid="reason-label">{label}</span>
              <span className="meter" aria-hidden="true">
                <span style={{ width: `${waiting === 0 ? 0 : Math.round((count / waiting) * 100)}%` }} />
              </span>
              <b data-testid="reason-count">{count}</b>
            </div>
          ))}
          {reasons.length === 0 ? <p>Nothing is queued.</p> : null}
        </Card>
      ) : null}
    </div>
  );
}
